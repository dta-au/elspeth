"""PostgreSQL proof: one resume puts right what several workers left when each stopped on an error.

The scenarios are those of
``tests/integration/pipeline/test_many_items_stop_on_an_error.py``. The run
that nothing stopped stays on SQLite, so each case also compares the two
databases with each other.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline.test_many_items_stop_on_an_error import (
    _LOWERED_BUDGET,
    SIZES,
    STOPS,
    scenario_each_resume_stops_at_the_next_failed_group,
    scenario_many_followers_stop_on_an_error,
)

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("stop", STOPS)
def test_many_followers_that_stop_on_an_error_change_no_result_on_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres_url: str, stop: str, size: str
) -> None:
    scenario_many_followers_stop_on_an_error(
        tmp_path, monkeypatch, stop=STOPS[stop], size=SIZES[size], leader_stops=True, db_url=postgres_url
    )


def test_an_expansion_of_more_rows_than_one_statement_binds_is_finished_on_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres_url: str
) -> None:
    scenario_many_followers_stop_on_an_error(
        tmp_path,
        monkeypatch,
        stop=STOPS["expansion-committed"],
        size=(1, _LOWERED_BUDGET + 1, True),
        leader_stops=True,
        db_url=postgres_url,
    )


@pytest.mark.parametrize(("rows", "page"), [(2, None), (5, 2)], ids=["two-rows", "more-groups-than-one-page"])
def test_each_resume_carries_only_its_own_failed_group_outwards_on_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres_url: str, rows: int, page: int | None
) -> None:
    scenario_each_resume_stops_at_the_next_failed_group(tmp_path, monkeypatch, rows=rows, page=page, db_url=postgres_url)
