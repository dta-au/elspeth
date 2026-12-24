"""Real operation publication from a promoted RUN, through final source evidence."""

from collections.abc import Iterator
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
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import PayloadDeclarationKind, PayloadEdgeRole
from elspeth.core.landscape.schema import operations_table as operations
from elspeth.core.landscape.schema import payload_associations_table as fields
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_declarations_table as declarations
from elspeth.core.landscape.schema import payload_edges_table as edges
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.runtime import RunPayloadPublication, RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.landscape import leader_token_for, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload
from tests.fixtures.stores import MockPayloadStore


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'operations.db'}") as db:
        yield db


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

    def attempt_ids(self) -> set[str]:
        with self.db.read_only_connection() as conn:
            return set(conn.scalars(select(attempts.c.attempt_id)))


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

    @pytest.mark.parametrize("failed", [False, True])
    def test_zero_edge_declaration_without_source_output(self, active: _Run, failed: bool) -> None:
        operation = active.begin()
        if failed:
            active.factory.execution.complete_operation(
                operation, "failed", coordination_token=active.token, error="read failed", duration_ms=1
            )
        else:
            active.complete(operation)
        with active.db.read_only_connection() as conn:
            assert conn.execute(
                select(declarations.c.kind, declarations.c.metadata_sha256, declarations.c.edge_count).where(
                    declarations.c.operation_id == operation
                )
            ).one() == (PayloadDeclarationKind.SOURCE_LOAD, None, 0)
            assert conn.scalar(select(edges.c.publication_id)) is None

    @pytest.mark.parametrize(("node_id", "critical"), [("source", True), ("fixed", False)])
    def test_exact_source_fields_and_input_edge(self, active: _Run, node_id: str, critical: bool) -> None:
        source_input = {"source_plugin": "csv"}
        output = {"count": 4}
        op = active.begin(source_input, node_id=node_id)
        src, dst = stable_hash(source_input), stable_hash(output)
        active.complete(op, output)
        with active.db.read_only_connection() as conn:
            assert conn.execute(
                select(
                    operations.c.input_data_ref, operations.c.input_data_hash, operations.c.output_data_ref, operations.c.output_data_hash
                )
            ).one() == (src, src, dst, dst)
            publication_id = conn.scalar(
                select(publications.c.publication_id).where(
                    publications.c.owner_table == "operations", publications.c.owner_key == op, publications.c.operation_id == op
                )
            )
            assert publication_id is not None
            assert set(
                conn.execute(
                    select(fields.c.field_name, fields.c.sha256, fields.c.critical).where(fields.c.publication_id == publication_id)
                )
            ) == {("input_data_ref", src, critical), ("output_data_ref", dst, critical)}
            assert conn.execute(
                select(edges.c.role, edges.c.left_sha256, edges.c.right_sha256).where(edges.c.publication_id == publication_id)
            ).one() == (PayloadEdgeRole.CLASSIFICATION_INPUT, dst, src)

    def test_snapshot_roles_and_repeated_provenance(self, active: _Run) -> None:
        child = active.store.store(b"finite source bytes")
        metadata = {"source_snapshot_ref": child, "source_snapshot_version": 2}
        ids = [active.begin({"snapshot_for_resume": True}) for _ in range(2)]
        for op in ids:
            active.complete(op, metadata)
        with active.db.read_only_connection() as conn:
            pub = publications.c
            declaration = declarations.c
            records = conn.execute(
                select(pub.operation_id, declaration.metadata_sha256, declaration.snapshot_child_sha256, declaration.edge_count)
                .join_from(publications, declarations, declaration.publication_id == pub.publication_id)
                .where(declaration.kind == PayloadDeclarationKind.SOURCE_LOAD)
            ).all()
            assert set(records) == {(op, stable_hash(metadata), child, 1) for op in ids}
            assert conn.scalars(select(edges.c.role)).all() == [PayloadEdgeRole.SNAPSHOT_CHILD] * 2
            child_fields = fields.c
            assert conn.scalars(select(child_fields.critical).where(child_fields.field_name == "source_snapshot_ref")).all() == [False] * 2

    def test_duplicate_and_foreign_refusals_never_acquire(self, active: _Run) -> None:
        op = active.begin()
        active.complete(op)
        active.factory.run_lifecycle.begin_run({}, "v1", run_id="other")
        before = active.attempt_ids()
        with pytest.raises(FrameworkBugError, match="non-existent"):
            active.complete("missing", {"key": 1})
        with pytest.raises(FrameworkBugError, match="already-completed"):
            active.complete(op, {"key": 2})
        with pytest.raises(AuditIntegrityError, match="foreign run"):
            active.factory.execution.complete_operation(
                op, "completed", coordination_token=leader_token_for(active.db, "other"), output_data={"key": 3}, duration_ms=4
            )
        assert active.attempt_ids() == before

    @pytest.mark.parametrize("on_begin", [False, True])
    def test_publication_failure_rolls_back_business_dml(self, active: _Run, on_begin: bool) -> None:
        identity = None if on_begin else active.begin()
        observed: list[str] = []

        def fail(connection: Connection, cursor: object, statement: str, params: object, context: ExecutionContext, many: bool) -> None:
            operation = context.invoked_statement
            if isinstance(operation, Insert) and operation.table is publications:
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
            assert conn.scalar(select(fields.c.field_name)) is None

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
            {"source_snapshot_ref": "a" * 64, "source_snapshot_version": 2.0},
            {"source_snapshot_ref": "A" * 64, "source_snapshot_version": 2},
            {"source_snapshot_ref": "a" * 64, "source_snapshot_version": 2, "extra": 1},
            {"source_snapshot_version": 2},
            {"count": 4},
        ],
    )
    def test_invalid_declared_metadata_cannot_complete_source(self, active: _Run, bad: dict[str, object]) -> None:
        identity = active.begin({"snapshot_for_resume": True})
        with pytest.raises(AuditIntegrityError, match="snapshot"):
            active.complete(identity, bad)
        observed = active.factory.execution.get_operation(identity)
        assert observed is not None and observed.status == "open"
        with active.db.read_only_connection() as conn:
            assert conn.scalar(select(edges.c.publication_id)) is None

    @pytest.mark.parametrize("race_before_acquisition", [True, False])
    def test_winning_completion_prevents_further_output(
        self, active: _Run, monkeypatch: pytest.MonkeyPatch, race_before_acquisition: bool
    ) -> None:
        """Exercise a winner at each side of acquisition, with no database lock held."""
        identity = active.begin()
        before = active.attempt_ids()
        acquire = RunPayloadStore.store

        def compete(self: RunPayloadStore, content: bytes) -> str:
            if race_before_acquisition:
                active.complete(identity)
            digest = acquire(self, content)
            if not race_before_acquisition:
                active.complete(identity)
            return digest

        monkeypatch.setattr(RunPayloadStore, "store", compete)
        if race_before_acquisition:
            with pytest.raises(PayloadAuthorityError, match="open operation"):
                active.complete(identity, {"late": True})
            assert active.attempt_ids() == before
        else:
            with pytest.raises(FrameworkBugError, match="already-completed"):
                active.complete(identity, {"late": True})
            assert len(active.attempt_ids() - before) == 1
        with active.db.read_only_connection() as conn:
            assert conn.execute(select(operations.c.status, operations.c.output_data_ref)).one() == ("completed", None)
            assert conn.scalar(select(fields.c.sha256)) is None
            assert conn.execute(select(declarations.c.edge_count).where(declarations.c.operation_id == identity)).scalar_one() == 0

    def test_lost_confirmation_cannot_report_success(self, active: _Run, monkeypatch: pytest.MonkeyPatch) -> None:
        identity = active.begin()
        reads: list[str] = []

        def reject(self: RunPayloadPublication, conn: Connection) -> bool:
            reads.append(conn.execute(select(operations.c.status)).scalar_one())
            return False

        monkeypatch.setattr(RunPayloadPublication, "matches_on", reject)
        with pytest.raises(PayloadCommitUnknown, match="not confirmed"):
            active.complete(identity, {"count": 3})
        assert reads == ["completed"]
        with active.db.read_only_connection() as conn:
            assert conn.scalar(select(operations.c.output_data_ref)) == stable_hash({"count": 3})
            assert conn.scalar(select(fields.c.sha256)) == stable_hash({"count": 3})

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
            assert conn.scalar(select(fields.c.field_name)) is None

    @pytest.mark.parametrize("field", ["input_data_ref", "output_data_ref"])
    def test_open_owner_bindings_must_match_before_output_acquisition(self, active: _Run, field: str) -> None:
        identity = active.begin({"source_plugin": "csv"})
        before = active.attempt_ids()
        with active.db.write_connection() as conn:
            conn.execute(operations.update().where(operations.c.operation_id == identity).values({field: "0" * 64}))
        with pytest.raises(AuditIntegrityError, match="open operation"):
            active.complete(identity, {"count": 4})
        assert active.attempt_ids() == before
        with active.db.read_only_connection() as conn:
            assert conn.scalar(select(operations.c.status)) == "open"
            assert conn.scalar(select(declarations.c.kind).where(declarations.c.operation_id == identity)) is None

    def test_non_source_operation_keeps_both_direct_fields_without_source_edges(self, active: _Run) -> None:
        op = active.factory.execution.begin_operation(
            "source", "runtime_preflight", coordination_token=active.token, input_data={"value": 1}
        )
        active.complete(op.operation_id, {"pass": True})
        with active.db.read_only_connection() as conn:
            assert set(conn.execute(select(fields.c.field_name, fields.c.sha256, fields.c.critical))) == {
                ("input_data_ref", stable_hash({"value": 1}), True),
                ("output_data_ref", stable_hash({"pass": True}), True),
            }
            assert conn.scalar(select(edges.c.publication_id)) is None
            assert (
                conn.scalar(select(declarations.c.kind).where(declarations.c.operation_id == op.operation_id))
                == PayloadDeclarationKind.PLAIN
            )


class TestOperationPublicationSQLite(OperationCases):
    """SQLite owner-connection checks."""
