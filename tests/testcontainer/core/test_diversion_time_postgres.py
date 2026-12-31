"""A diverted row carries the true start time of the run with a PostgreSQL Landscape too."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.fixtures.diversion_time import assert_a_diverted_row_carries_the_true_start_time
from tests.helpers.postgres_target import postgres_test_target

from elspeth.core.landscape import LandscapeDB

pytestmark = pytest.mark.testcontainer


def test_a_diverted_row_carries_the_true_start_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        LandscapeDB(url).close()
        assert_a_diverted_row_carries_the_true_start_time(tmp_path, url, monkeypatch)
