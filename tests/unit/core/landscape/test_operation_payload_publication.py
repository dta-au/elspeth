"""Real operation publication from a promoted RUN, through final source evidence."""

from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import Connection, Insert, event, select
from sqlalchemy.engine.interfaces import ExecutionContext

from elspeth.contracts import Determinism, FrameworkBugError, NodeType
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadAuthorityError
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.operation_payloads import OperationPayload
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import operations_table as operations
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.landscape import leader_token_for, register_test_node
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import active_run_payload
from tests.fixtures.stores import MockPayloadStore
from tests.helpers.payload_writes import owner_uses


@dataclass(frozen=True, slots=True)
class _Run:
    db: LandscapeDB
    store: RunPayloadStore
    factory: RecorderFactory
    token: CoordinationToken

    def begin(self, data: dict[str, object] | None = None, *, node_id: str = "source") -> str:
        return self.factory.execution.begin_operation(node_id, "source_load", coordination_token=self.token, input_data=data).operation_id

    def complete(self, operation_id: str, data: dict[str, object] | None = None) -> None:
        self.factory.execution.complete_operation(
            operation_id, "completed", coordination_token=self.token, output_data=data, duration_ms=4.5
        )

    def sites(self, op: str) -> set[tuple[str, str]]:
        prefix = stable_hash((self.store.run_id, "operations", op))
        return {
            (site[64:], digest)
            for _, _, _, purpose, site, digest in owner_uses(self.db, "RUN", self.store.run_id)
            if purpose == "CONTENT" and site.startswith(prefix)
        }


class OperationCases:
    @pytest.fixture
    def active(self, ledger_db: LandscapeDB, tmp_path: Path) -> _Run:
        store = active_run_payload(ledger_db, tmp_path / "payload", "run")
        factory = RecorderFactory(ledger_db, payload_store=store)
        token = leader_token_for(ledger_db, "run")
        for node_id, determinism in (("source", Determinism.IO_READ), ("fixed", Determinism.DETERMINISTIC)):
            factory.data_flow.register_node(
                plugin_name="loader",
                node_type=NodeType.SOURCE,
                plugin_version="1",
                config={},
                node_id=node_id,
                determinism=determinism,
                schema_config=SchemaConfig.from_dict({"mode": "observed"}),
                coordination_token=token,
            )
        return _Run(ledger_db, store, factory, token)

    def test_empty_readings_take_distinct_occurrences_without_rows(self, active: _Run) -> None:
        """Control for the operation allocator, independent of row identity."""
        for _ in range(2):
            active.complete(active.begin(), {"count": 0})
        operations_read = active.factory.execution.get_operations_for_run(active.store.run_id)
        assert sorted(op.occurrence_index for op in operations_read) == [0, 1]
        assert active.factory.query.get_rows(active.store.run_id) == []

    @pytest.mark.parametrize("failed", [False, True])
    def test_empty_operation_has_no_sites(self, active: _Run, failed: bool) -> None:
        operation = active.begin()
        if failed:
            active.factory.execution.complete_operation(
                operation, "failed", coordination_token=active.token, error="read failed", duration_ms=1
            )
        else:
            active.complete(operation)
        with active.db.read_only_connection() as conn:
            assert conn.execute(select(operations.c.status, operations.c.output_data_ref)).one() == (
                "failed" if failed else "completed",
                None,
            )
        assert active.sites(operation) == set()

    @pytest.mark.parametrize("node_id", ["source", "fixed"])
    def test_exact_source_fields_and_classification_input(self, active: _Run, node_id: str) -> None:
        source_input: dict[str, object] = {"source_plugin": "csv"}
        output: dict[str, object] = {"count": 4}
        op = active.begin(source_input, node_id=node_id)
        src, dst = stable_hash(source_input), stable_hash(output)
        assert active.sites(op) == {(stable_hash("input_data_ref"), src)}
        active.complete(op, output)
        with active.db.read_only_connection() as conn:
            assert conn.execute(
                select(
                    operations.c.input_data_ref, operations.c.input_data_hash, operations.c.output_data_ref, operations.c.output_data_hash
                )
            ).one() == (src, src, dst, dst)
        assert active.sites(op) == {(stable_hash("input_data_ref"), src), (stable_hash("output_data_ref"), dst)}

    def test_lost_input_site_cannot_be_extended(self, active: _Run) -> None:
        op = active.begin({"snapshot_for_resume": False})
        with active.db.write_connection() as conn:
            conn.exec_driver_sql("DROP TRIGGER trg_payload_uses_delete" + (" ON payload_uses" if conn.dialect.name == "postgresql" else ""))
            assert conn.execute(uses.delete()).rowcount == 1
        with pytest.raises(AuditIntegrityError, match="site"):
            active.complete(op, {"count": 4})
        assert active.sites(op) == set()
        with active.db.read_only_connection() as conn:
            assert conn.execute(select(operations.c.status, operations.c.output_data_ref)).one() == ("open", None)

    def test_snapshot_roles_and_repeated_provenance(self, active: _Run) -> None:
        child = active.store.store(b"finite source bytes")
        metadata = {"source_snapshot_ref": child, "source_snapshot_version": 3}
        ids = [active.begin({"snapshot_for_resume": True}) for _ in range(2)]
        for op in ids:
            active.complete(op, metadata)
            assert active.sites(op) == {
                (stable_hash("input_data_ref"), stable_hash({"snapshot_for_resume": True})),
                (stable_hash("output_data_ref"), stable_hash(metadata)),
                (stable_hash("source_snapshot_ref"), child),
            }

    def test_duplicate_and_foreign_refusals_never_acquire(self, active: _Run) -> None:
        op = active.begin()
        active.complete(op)
        active.factory.run_lifecycle.begin_run({}, "v1", run_id="other")
        before = owner_uses(active.db, "RUN", active.store.run_id)
        with pytest.raises(FrameworkBugError, match="non-existent"):
            active.complete("missing", {"key": 1})
        with pytest.raises(FrameworkBugError, match="already-completed"):
            active.complete(op, {"key": 2})
        with pytest.raises(AuditIntegrityError, match="foreign run"):
            active.factory.execution.complete_operation(
                op, "completed", coordination_token=leader_token_for(active.db, "other"), output_data={"key": 3}, duration_ms=4
            )
        assert owner_uses(active.db, "RUN", active.store.run_id) == before

    @pytest.mark.parametrize("on_begin", [False, True])
    def test_publication_failure_rolls_back_business_dml(self, active: _Run, on_begin: bool) -> None:
        identity = None if on_begin else active.begin()
        observed: list[str] = []

        def fail(connection: Connection, cursor: object, statement: str, params: object, context: ExecutionContext, many: bool) -> None:
            operation = context.invoked_statement
            if isinstance(operation, Insert) and operation.table is uses:
                observed.append(connection.execute(select(operations.c.status)).scalar_one())
                raise LookupError("publication interrupted")

        event.listen(active.db.engine, "after_cursor_execute", fail)
        try:
            with pytest.raises(LookupError, match="publication interrupted"):
                if identity is None:
                    active.begin({"source_plugin": "csv"})
                else:
                    active.complete(identity, {"value": True})
        finally:
            event.remove(active.db.engine, "after_cursor_execute", fail)
        assert observed == ["open" if on_begin else "completed"]
        with active.db.read_only_connection() as conn:
            assert conn.scalar(select(operations.c.status)) == (None if on_begin else "open")
            assert conn.scalar(select(uses.c.site)) is None

    def test_refuses_wrong_store_before_writing(self, active: _Run, tmp_path: Path) -> None:
        raw = FilesystemPayloadStore(tmp_path / "unbound")
        for store in (None, MockPayloadStore(), raw):
            repo = RecorderFactory(active.db, payload_store=store).execution
            with pytest.raises(AuditIntegrityError, match="payload"):
                repo.begin_operation("source", "source_load", coordination_token=active.token, input_data={"unsafe": True})
        assert not tuple(raw.base_path.iterdir())
        with active.db.read_only_connection() as conn:
            assert conn.scalar(select(operations.c.operation_id)) is None

    def test_audit_only_payload_io_stays_outside_transactions(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        observed: list[bytes] = []

        class TransientStore(MockPayloadStore):
            def store(self, content: bytes) -> str:
                require_no_active_transaction(ledger_db.engine)
                observed.append(content)
                return super().store(content)

        factory = RecorderFactory(ledger_db, payload_store=TransientStore())
        factory.run_lifecycle.begin_run({}, "v1", run_id="scratch")
        token = leader_token_for(ledger_db, "scratch")
        register_test_node(factory.data_flow, "scratch", "source", node_type=NodeType.SOURCE)
        op = factory.execution.begin_operation("source", "source_load", coordination_token=token, input_data={"n": 1})
        factory.execution.complete_operation(op.operation_id, "completed", coordination_token=token, output_data={"n": 2}, duration_ms=1)
        assert observed == [b'{"n":1}', b'{"n":2}']
        raw = FilesystemPayloadStore(tmp_path / "unbound")
        with pytest.raises(AuditIntegrityError, match="payload"):
            RecorderFactory(ledger_db, payload_store=raw).execution.begin_operation(
                "source", "source_load", coordination_token=token, input_data={"n": 3}
            )
        assert not tuple(raw.base_path.iterdir())

    @pytest.mark.parametrize(
        "bad",
        [
            {"source_snapshot_ref": "a" * 64, "source_snapshot_version": True},
            {"source_snapshot_ref": "a" * 64, "source_snapshot_version": 1},
            {"source_snapshot_ref": "a" * 64, "source_snapshot_version": 3.0},
            {"source_snapshot_ref": "A" * 64, "source_snapshot_version": 3},
            {"source_snapshot_ref": "a" * 64, "source_snapshot_version": 3, "extra": 1},
            {"source_snapshot_version": 3},
            {"count": 4},
        ],
    )
    def test_invalid_declared_metadata_cannot_complete_source(self, active: _Run, bad: dict[str, object]) -> None:
        identity = active.begin({"snapshot_for_resume": True})
        with pytest.raises(AuditIntegrityError, match="snapshot"):
            active.complete(identity, bad)
        observed = active.factory.execution.get_operation(identity)
        assert observed is not None and observed.status == "open"
        assert active.sites(identity) == {(stable_hash("input_data_ref"), stable_hash({"snapshot_for_resume": True}))}

    @pytest.mark.parametrize("race_before_acquisition", [True, False])
    def test_winning_completion_prevents_further_output(
        self, active: _Run, monkeypatch: pytest.MonkeyPatch, race_before_acquisition: bool
    ) -> None:
        """Exercise a winner at each side of acquisition, with no database lock held."""
        identity = active.begin()
        verify = RunPayloadStore.verify

        def compete(self: RunPayloadStore, *args, **kwargs):
            if race_before_acquisition:
                active.complete(identity)
            facts = verify(self, *args, **kwargs)
            if not race_before_acquisition:
                active.complete(identity)
            return facts

        monkeypatch.setattr(RunPayloadStore, "verify", compete)
        if race_before_acquisition:
            with pytest.raises(PayloadAuthorityError, match="open operation"):
                active.complete(identity, {"late": True})
        else:
            with pytest.raises(FrameworkBugError, match="already-completed"):
                active.complete(identity, {"late": True})
        assert active.sites(identity) == set()
        with active.db.read_only_connection() as conn:
            assert conn.execute(select(operations.c.status, operations.c.output_data_ref)).one() == ("completed", None)

    def test_lost_confirmation_cannot_report_success(self, active: _Run, monkeypatch: pytest.MonkeyPatch) -> None:
        identity = active.begin()
        reads: list[str] = []

        def reject(self: OperationPayload, conn: Connection, operation: object) -> bool:
            reads.append(conn.execute(select(operations.c.status)).scalar_one())
            return False

        monkeypatch.setattr(OperationPayload, "matches_on", reject)
        with pytest.raises(PayloadCommitUnknown, match="not confirmed"):
            active.complete(identity, {"count": 3})
        assert reads == ["completed"]
        with active.db.read_only_connection() as conn:
            assert conn.scalar(select(operations.c.output_data_ref)) == stable_hash({"count": 3})
            assert conn.scalar(select(uses.c.digest)) == stable_hash({"count": 3})

    def test_changed_operation_cannot_publish_the_original_input(self, active: _Run) -> None:
        """A write changed after INSERT must fail before an inconsistent publication commits."""

        def drift(connection: Connection, cursor: object, statement: str, params: object, context: ExecutionContext, many: bool) -> None:
            operation = context.invoked_statement
            if isinstance(operation, Insert) and operation.table is operations:
                connection.execute(operations.update().values(input_data_ref="0" * 64))

        event.listen(active.db.engine, "after_cursor_execute", drift)
        try:
            with pytest.raises(AuditIntegrityError, match="Operation row differs"):
                active.begin({"source_plugin": "csv"})
        finally:
            event.remove(active.db.engine, "after_cursor_execute", drift)
        with active.db.read_only_connection() as conn:
            assert conn.scalar(select(operations.c.operation_id)) is None
            assert conn.scalar(select(uses.c.site)) is None

    @pytest.mark.parametrize("field", ["input_data_ref", "output_data_ref"])
    def test_open_owner_bindings_must_match_before_output_acquisition(self, active: _Run, field: str) -> None:
        identity = active.begin({"source_plugin": "csv"})
        before = owner_uses(active.db, "RUN", active.store.run_id)
        with active.db.write_connection() as conn:
            conn.execute(operations.update().where(operations.c.operation_id == identity).values({field: "0" * 64}))
        with pytest.raises(AuditIntegrityError, match="open operation"):
            active.complete(identity, {"count": 4})
        assert owner_uses(active.db, "RUN", active.store.run_id) == before
        with active.db.read_only_connection() as conn:
            assert conn.scalar(select(operations.c.status)) == "open"

    def test_non_source_operation_keeps_both_direct_fields_without_source_edges(self, active: _Run) -> None:
        op = active.factory.execution.begin_operation(
            "source", "runtime_preflight", coordination_token=active.token, input_data={"value": 1}
        )
        active.complete(op.operation_id, {"pass": True})
        assert active.sites(op.operation_id) == {
            (stable_hash("input_data_ref"), stable_hash({"value": 1})),
            (stable_hash("output_data_ref"), stable_hash({"pass": True})),
        }


class TestOperationPublicationSQLite(OperationCases):
    """SQLite owner-connection checks."""
