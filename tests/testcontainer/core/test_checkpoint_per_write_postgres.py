"""One checkpoint for each output write, and a resume beside it, on PostgreSQL.

The twin of ``tests/integration/pipeline/test_checkpoint_per_write.py``. Run
with ``pytest -m testcontainer -n 0``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline.test_checkpoint_per_write import check_a_run_that_ended_beside_its_checkpoint, check_two_outputs

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


@pytest.mark.parametrize("where", ["before", "inside", "after"])
def test_a_run_that_ended_beside_its_checkpoint_resumes_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str) -> None:
    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB.from_url(url)
        assert db.engine.dialect.name == "postgresql"
        try:
            check_a_run_that_ended_beside_its_checkpoint(tmp_path, monkeypatch, db, where)
        finally:
            db.close()


def test_two_outputs_have_one_checkpoint_each_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB.from_url(url)
        try:
            check_two_outputs(tmp_path, monkeypatch, db)
        finally:
            db.close()
