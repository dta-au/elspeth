"""Run-bound acquisition, publication, retries and pin checks on PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import pytest
from sqlalchemy import select
from tests.fixtures.landscape import make_factory, register_test_node
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.core.payload_ledger.test_plugin_access import _assert_web_user_scope
from tests.unit.core.payload_ledger.test_runtime import RuntimeCases, promoted, staged

from elspeth.contracts.enums import NodeType
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import operations_table, payload_attempts_table
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.arbitration import PayloadContentionError

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresRuntime(RuntimeCases):
    def test_plugin_port_applies_web_user_scope(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _assert_web_user_scope(ledger_db, tmp_path / "payloads")

    def test_operation_lock_precedes_attempt_admission(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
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
            with (
                patch.object(files, "verify_member", side_effect=AssertionError("admission blocked")),
                patch.object(RunPayloadPolicy, "deadline", lambda policy: monotonic() + 2),
            ):
                blocked = pool.submit(scoped.store, b"blocked")
                with pytest.raises(PayloadContentionError):
                    blocked.result(timeout=15)
            assert conn.execute(select(payload_attempts_table.c.attempt_id)).all() == []
        assert store.retrieve(scoped.store(b"accepted")) == b"accepted"
