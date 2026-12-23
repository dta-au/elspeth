"""Sequential holds resumed on PostgreSQL.

The PostgreSQL twin of ``tests/integration/pipeline/test_sequential_holds_resume.py``
and ``test_sequential_holds_restore_readers.py``: the same test functions, run
with this module's ``new_database`` fixture, which gives every run its own
database on one server. Run with ``pytest -m testcontainer -n 0``.

The pair matrix runs here with a fault only, at the cuts where the second step
holds rows.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline import test_sequential_holds_restore_readers as reader_suite
from tests.integration.pipeline import test_sequential_holds_resume as sqlite_suite

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_server() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def new_database(postgres_server: str) -> Iterator[Callable[[], str]]:
    """A factory of empty databases on the module's PostgreSQL server."""
    admin = create_engine(postgres_server, isolation_level="AUTOCOMMIT")

    def create() -> str:
        name = f"holds_{uuid.uuid4().hex}"
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        return make_url(postgres_server).set(database=name).render_as_string(hide_password=False)

    try:
        yield create
    finally:
        admin.dispose()


test_two_passthrough_aggregations_in_a_row_resume_on_postgres = sqlite_suite.test_two_passthrough_aggregations_in_a_row_resume
test_a_token_held_three_times_resumes_on_postgres = sqlite_suite.test_a_token_held_three_times_resumes_as_the_uninterrupted_run
test_a_resumed_run_that_is_cut_again_resumes_on_postgres = (
    sqlite_suite.test_a_resumed_run_that_is_cut_again_resumes_as_the_uninterrupted_run
)
test_a_fault_inside_a_release_resumes_on_postgres = sqlite_suite.test_a_fault_inside_a_release_resumes_as_the_uninterrupted_run
test_a_hold_settled_by_a_retried_batch_is_not_a_duplicate_on_postgres = (
    sqlite_suite.test_a_hold_settled_by_a_retried_batch_is_not_a_duplicate
)
test_two_holds_in_a_row_are_not_a_duplicate_acceptance_on_postgres = (
    reader_suite.test_two_holds_of_one_token_in_a_row_are_not_a_duplicate_acceptance
)
test_a_double_write_is_still_a_duplicate_acceptance_on_postgres = (
    reader_suite.test_a_double_write_beside_a_settled_hold_is_still_a_duplicate_acceptance
)
test_an_open_hold_before_a_settled_one_is_a_duplicate_on_postgres = (
    reader_suite.test_an_open_hold_before_a_settled_one_is_a_duplicate_acceptance
)
test_a_released_hold_inside_the_branch_is_no_release_on_postgres = (
    reader_suite.test_a_released_hold_inside_the_branch_is_no_row_union_release
)
test_a_step_reads_only_its_own_acceptance_on_postgres = reader_suite.test_a_step_reads_only_its_own_acceptance_of_a_token_held_before
test_a_step_owes_no_release_for_an_earlier_step_on_postgres = (
    reader_suite.test_a_step_owes_no_release_for_the_completed_batch_of_an_earlier_step
)
test_a_row_union_release_is_the_only_lineage_change_on_postgres = (
    reader_suite.test_a_row_union_release_is_the_only_lineage_change_restore_accepts
)
test_a_token_no_row_union_released_keeps_its_lineage_on_postgres = (
    reader_suite.test_a_token_no_row_union_released_keeps_its_recorded_lineage
)


@pytest.mark.parametrize("pair", sqlite_suite.PAIRS, ids=sqlite_suite._id)
def test_every_accepted_pair_resumes_after_a_fault_on_postgres(
    tmp_path: Path, new_database: Callable[[], str], pair: tuple[str, str]
) -> None:
    if sqlite_suite.build_refusal(tmp_path / "build", sqlite_suite.pipeline_body(pair)) is not None:
        pytest.skip("the graph build refuses this pair")
    if pair[1] == "queue":
        pytest.skip("a queue holds nothing at a barrier, so no cut has a later hold")
    states = sqlite_suite.assert_cuts_resume_as_control(
        tmp_path, pair, fault=True, database_url=new_database, only_cuts_with_a_later_hold=True
    )
    assert any(held[1][1] for held in states), states
