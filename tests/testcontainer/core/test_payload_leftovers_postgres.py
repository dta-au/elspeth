"""Files that no ledger row accounts for, against a disposable PostgreSQL authority."""

from pathlib import Path

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.cli.test_purge_during_run import FROZEN_CASES, assert_run_meets_frozen_content
from tests.unit.cli.test_reconcile_payloads_command import assert_managed_reconcile
from tests.unit.cli.test_reconcile_payloads_resume import CASES, assert_stopped_run_can_go_on
from tests.unit.cli.test_reconcile_payloads_run import (
    ADOPTIONS,
    MODES,
    assert_run_keeps_the_leftover_it_uses,
    assert_run_meets_removal,
    assert_unrecorded_unlink_never_takes_a_file_of_a_run,
)
from tests.unit.core.payload_ledger.test_leftovers import LeftoverCases
from tests.unit.core.payload_ledger.test_leftovers import root as root
from tests.unit.core.payload_ledger.test_leftovers import second as second
from tests.unit.core.payload_ledger.test_leftovers import store as store

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresLeftovers(LeftoverCases):
    """Run the same filesystem and committed-state assertions on PostgreSQL, with row locks in place of the write lock."""


@pytest.mark.parametrize("mode", MODES)
def test_run_meets_a_removal_postgres(tmp_path: Path, mode: str) -> None:
    with postgres_test_target(driver="psycopg") as url, postgres_test_target(driver="psycopg") as donor_url:
        assert_run_meets_removal(tmp_path, url, donor_url, mode)


@pytest.mark.parametrize("order", ADOPTIONS)
def test_run_keeps_the_leftover_it_uses_postgres(tmp_path: Path, order: str) -> None:
    with postgres_test_target(driver="psycopg") as url, postgres_test_target(driver="psycopg") as donor_url:
        assert_run_keeps_the_leftover_it_uses(tmp_path, url, donor_url, order)


def test_unrecorded_unlink_never_takes_a_file_of_a_run_postgres(tmp_path: Path) -> None:
    with postgres_test_target(driver="psycopg") as url, postgres_test_target(driver="psycopg") as donor_url:
        assert_unrecorded_unlink_never_takes_a_file_of_a_run(tmp_path, url, donor_url)


@pytest.mark.parametrize("case", FROZEN_CASES)
def test_run_meets_frozen_content_postgres(tmp_path: Path, case: str) -> None:
    with postgres_test_target(driver="psycopg") as url:
        assert_run_meets_frozen_content(tmp_path, url, case)


@pytest.mark.parametrize("snapshot", [False, True], ids=["source still being read", "source sealed before the rows"])
@pytest.mark.parametrize("case", CASES)
def test_stopped_run_postgres(tmp_path: Path, case: str, snapshot: bool) -> None:
    with postgres_test_target(driver="psycopg") as url, postgres_test_target(driver="psycopg") as donor_url:
        assert_stopped_run_can_go_on(tmp_path, url, donor_url, case, snapshot)


def test_managed_reconcile_postgres(tmp_path: Path) -> None:
    with postgres_test_target(driver="psycopg") as url:
        assert_managed_reconcile(tmp_path, url)
