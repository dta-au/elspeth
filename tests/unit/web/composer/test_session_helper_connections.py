"""Connection lifetime for tests that exercise a persisted composer session."""

import gc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from weakref import ref

from sqlalchemy import select

from elspeth.web.sessions.models import sessions_table
from tests.unit.web.composer._helpers import _composer_service_with_session, _make_settings, _mock_catalog


def test_concurrent_checkouts_read_the_seeded_session_on_distinct_connections() -> None:
    service, session_id = _composer_service_with_session(_mock_catalog(), _make_settings())
    engine = service._session_engine
    assert engine is not None
    query = select(sessions_table.c.user_id).where(sessions_table.c.id == session_id)

    with ThreadPoolExecutor(max_workers=1) as executor, engine.connect() as first:
        first_driver = first.connection.driver_connection
        assert first.execute(query).scalar_one() == "test-user"

        def read_in_worker() -> str:
            with engine.connect() as second:
                assert second.connection.driver_connection is not first_driver
                return second.execute(query).scalar_one()

        assert executor.submit(read_in_worker).result() == "test-user"


def test_session_databases_are_unique_and_cleaned_up_with_their_engines() -> None:
    settings = _make_settings()
    first, _ = _composer_service_with_session(_mock_catalog(), settings)
    second, _ = _composer_service_with_session(_mock_catalog(), settings)
    first_engine = first._session_engine
    second_engine = second._session_engine
    assert first_engine is not None and first_engine.url.database is not None
    assert second_engine is not None and second_engine.url.database is not None
    first_path = Path(first_engine.url.database)
    second_path = Path(second_engine.url.database)
    assert first_path.is_file() and second_path.is_file()
    assert first_path.parent != second_path.parent

    first_ref = ref(first_engine)
    del first, first_engine
    gc.collect()
    assert first_ref() is None
    assert not first_path.parent.exists()
    assert second_path.is_file()
