"""Exercise the server's SQLSTATEs through the deployed PostgreSQL driver."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from elspeth.web.landscape_access import audit_store_did_not_answer, store_refuses_writes

pytestmark = pytest.mark.testcontainer


def test_only_disk_full_and_read_only_defer_writes(external_deployment_postgres_url: str) -> None:
    engine = create_engine(external_deployment_postgres_url)
    try:
        for state in ("25006", "53100", "53200", "28000", "42P01", "XX001"):
            with engine.connect() as connection, pytest.raises(DBAPIError) as raised:
                if state == "25006":
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    connection.exec_driver_sql("CREATE TABLE refused_write (n integer)")
                else:
                    # Exercise disk full without filling the test machine.
                    connection.exec_driver_sql(f"DO $$ BEGIN RAISE SQLSTATE '{state}' USING MESSAGE = 'same message'; END $$")
            assert raised.value.orig.diag.sqlstate == state
            assert store_refuses_writes(raised.value, engine) is (state in {"53100", "25006"})
            assert not audit_store_did_not_answer(raised.value, engine)
    finally:
        engine.dispose()
