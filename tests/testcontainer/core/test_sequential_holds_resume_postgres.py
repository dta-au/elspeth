"""Sequential holds resumed on PostgreSQL.

The PostgreSQL twin of ``tests/integration/pipeline/test_sequential_holds_resume.py``
and ``test_sequential_holds_restore_readers.py``: the same test functions, run
with this module's ``new_database`` fixture, which gives every run its own
database on one server. Run with ``pytest -m testcontainer -n 0``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator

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
