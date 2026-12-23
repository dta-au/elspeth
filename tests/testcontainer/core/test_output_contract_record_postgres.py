"""Each worker records each output contract of a transform once, on PostgreSQL.

The twin of ``tests/unit/engine/test_output_contract_record.py``. Run with
``pytest -m testcontainer -n 0``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.engine.test_output_contract_record import _CHECKS

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


@pytest.mark.parametrize("check", _CHECKS, ids=lambda check: check.__name__.removeprefix("check_"))
def test_record_of_output_contracts_on_postgres(check: Callable[[LandscapeDB], None]) -> None:
    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB.from_url(url)
        assert db.engine.dialect.name == "postgresql"
        try:
            check(db)
        finally:
            db.close()
