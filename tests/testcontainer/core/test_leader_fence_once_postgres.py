"""The steps of one leader transaction share its fence, on PostgreSQL.

The twin of ``tests/unit/core/landscape/test_leader_fence_once.py``. Run with
``pytest -m testcontainer -n 0``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_leader_fence_once import (
    CHECKS,
    _depose,
    _setup,
    check_no_other_connection_can_take_the_seat_between_the_fence_and_the_commit,
)

from elspeth.core.landscape.database import LandscapeDB, begin_write

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.mark.parametrize("check", CHECKS, ids=lambda check: check.__name__.removeprefix("check_"))
def test_leader_fence_once_on_postgres(
    url: str, check: Callable[[LandscapeDB, pytest.MonkeyPatch], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    with LandscapeDB.from_url(url) as db:
        assert db.engine.dialect.name == "postgresql"
        check(db, monkeypatch)


def test_no_other_connection_can_take_the_seat_on_postgres(url: str) -> None:
    with LandscapeDB.from_url(url) as db, LandscapeDB.from_url(url) as second:
        setup = _setup(db)

        def take() -> None:
            with begin_write(second.engine) as conn:
                conn.exec_driver_sql("SET LOCAL lock_timeout = '200ms'")
                _depose(conn, setup.run_id)

        check_no_other_connection_can_take_the_seat_between_the_fence_and_the_commit(setup, take)
