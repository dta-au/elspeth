"""PostgreSQL payload root provisioning and binding recheck."""

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg.errors import LockNotAvailable
from sqlalchemy import create_engine, make_url, select
from sqlalchemy.exc import OperationalError
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.provisioning_cases import NAMESPACE, BindingRecheckCases, ProvisioningCases, assert_ready

from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.payload_ledger.binding import PayloadBindingError, recheck_payload_binding
from elspeth.core.payload_ledger.provisioning import provision_payload_root

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    # Isolate each case inside the module's disposable database.
    schema = f"ledger_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:
        yield db


class TestPostgresPayloadRootProvisioning(ProvisioningCases):
    """Apply the provisioning cases under PostgreSQL."""


class TestPostgresPayloadBindingRecheck(BindingRecheckCases):
    """Apply the binding recheck cases under PostgreSQL."""

    def test_recheck_requires_write_marker_and_open_transaction_on_postgres(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        with ledger_db.engine.connect() as conn, conn.begin():
            assert conn.dialect.name == "postgresql"
            assert conn.in_transaction()
            assert WRITE_INTENT_OPTION not in conn.get_execution_options()
            with pytest.raises(PayloadBindingError) as unmarked:
                recheck_payload_binding(conn, binding)
            assert type(unmarked.value) is PayloadBindingError
        assert_ready(ledger_db, binding.root, binding)
        with ledger_db.engine.connect() as conn:
            conn.execution_options(**{WRITE_INTENT_OPTION: True})
            assert not conn.in_transaction()
            with pytest.raises(PayloadBindingError) as idle:
                recheck_payload_binding(conn, binding)
            assert type(idle.value) is PayloadBindingError
        assert_ready(ledger_db, binding.root, binding)
        with ledger_db.write_connection() as conn:
            recheck_payload_binding(conn, binding)

    def test_recheck_locks_namespace_row_for_update(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """RED (existence-level on base). The recheck holds the namespace row until the caller's transaction ends."""
        binding = provision_payload_root(ledger_db, tmp_path / "payloads")
        claim = select(namespaces.c.namespace).where(namespaces.c.namespace == NAMESPACE).with_for_update(nowait=True)
        with ledger_db.write_connection() as conn:
            recheck_payload_binding(conn, binding)
            with ledger_db.engine.connect() as other, pytest.raises(OperationalError) as error:
                other.execute(claim)
            assert type(error.value.orig) is LockNotAvailable
        # POSITIVE CONTROL: once the caller's transaction ends, the row is free.
        with ledger_db.engine.connect() as other, other.begin():
            assert other.execute(claim).scalar_one() == NAMESPACE
