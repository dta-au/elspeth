"""Run-bound registration and eligibility on PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from psycopg.errors import LockNotAvailable
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.sql.dml import Insert
from tests.fixtures import payload_postgres as postgres
from tests.fixtures.landscape import make_factory, register_test_node
from tests.fixtures.run_payload_admission import promoted, staged
from tests.unit.core.payload_ledger.test_plugin_access import _assert_web_user_scope
from tests.unit.core.payload_ledger.test_runtime import RuntimeCases

from elspeth.contracts.enums import NodeType
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import operations_table, payload_uses_table
from elspeth.core.payload_ledger.arbitration import PayloadContentionError

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresRuntime(RuntimeCases):
    def test_plugin_port_applies_web_user_scope(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _assert_web_user_scope(ledger_db, tmp_path / "payloads")

    def test_operation_lock_fences_registration(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path, policy=RunPayloadPolicy(operation_seconds=2))
        token = promoted(context)
        store = context.activate(token=token)
        owner = make_factory(ledger_db, payload_store=store)
        register_test_node(owner.data_flow, context.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        operation = owner.execution.begin_operation("source", "source_load", coordination_token=token)
        scoped = store.for_operation(operation.operation_id)
        with ThreadPoolExecutor(max_workers=1) as pool, ledger_db.write_connection() as conn:
            op = operations_table.c
            assert conn.scalar(select(op.status).where(op.operation_id == operation.operation_id).with_for_update()) == "open"
            # A short budget: the lock is never released, and the shipped budget would wait 30 s for it.
            blocked = pool.submit(scoped.store, b"blocked")
            with pytest.raises(PayloadContentionError):
                blocked.result(timeout=15)
            assert conn.execute(select(payload_uses_table.c.digest)).all() == []
        lock = select(op.status).where(op.operation_id == operation.operation_id).with_for_update(nowait=True)
        checked = False

        def require_operation_lock(_conn: Any, statement: Any, *_args: Any) -> None:
            nonlocal checked
            if isinstance(statement, Insert) and statement.table.name == payload_uses_table.name:
                with pytest.raises(DBAPIError) as error, ledger_db.engine.connect() as other:
                    other.execute(lock)
                assert isinstance(error.value.orig, LockNotAvailable)
                checked = True

        event.listen(ledger_db.engine, "after_execute", require_operation_lock)
        try:
            key = scoped.store(b"accepted")
        finally:
            event.remove(ledger_db.engine, "after_execute", require_operation_lock)
        assert checked
        with ledger_db.write_connection() as other:
            assert other.scalar(lock) == "open"
        assert store.retrieve(key) == b"accepted"
