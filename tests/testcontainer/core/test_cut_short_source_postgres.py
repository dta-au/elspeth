"""A source that was not read to its end is stored with its refusal in PostgreSQL too, and a restarted run names it."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline.test_cut_short_source_resume import _Pipeline, check_declared_column_resume

from elspeth.contracts import RunStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import run_sources_table, validation_errors_table
from elspeth.web.execution.accounting import load_run_accounting_from_db

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def postgres_db() -> Iterator[LandscapeDB]:
    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB.from_url(url)
        try:
            yield db
        finally:
            db.close()


def test_declared_column_resume(tmp_path: Path, postgres_db: LandscapeDB) -> None:
    check_declared_column_resume(tmp_path, postgres_db)


def test_the_state_and_its_refusal_are_stored_together(tmp_path: Path, postgres_db: LandscapeDB) -> None:
    pipeline = _Pipeline(tmp_path / "run", "csv", "quarantine", postgres_db)
    run_id = pipeline.interrupt()

    result = pipeline.resume(run_id)

    (cut,) = result.sources_cut_short
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert pipeline.named in cut.reason
    stored = run_sources_table.join(validation_errors_table, validation_errors_table.c.error_id == run_sources_table.c.cut_short_error_id)
    with postgres_db.engine.connect() as conn:
        assert conn.execute(select(validation_errors_table.c.error).select_from(stored)).scalars().all() == [cut.reason]
    assert load_run_accounting_from_db(postgres_db, landscape_run_id=run_id).sources_cut_short == [cut.sentence]

    damages: list[dict[str, Any]] = [
        {"lifecycle_state": "exhausted"},
        {"cut_short_error_id": None},
        {"cut_short_error_id": "verr_missing"},
    ]
    for damage in damages:
        with pytest.raises(IntegrityError), postgres_db.engine.begin() as conn:
            conn.execute(update(run_sources_table).values(**damage))
