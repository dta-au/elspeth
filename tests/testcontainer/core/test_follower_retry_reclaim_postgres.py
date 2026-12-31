"""PostgreSQL proof: a re-claim after a follower's in-claim retry, and the outcomeless-FAILED finalise refusal.

RULINGS 2026-09-26 Q2. The scenarios in
``tests/integration/engine/test_follower_retry_and_reclaim.py`` run here
unchanged against a real PostgreSQL Landscape: the claim attempt base must
clear the same ``UNIQUE(token_id, step_index, attempt)`` /
``UNIQUE(token_id, node_id, attempt)`` constraints, and ``complete_run``'s
outcomeless-FAILED arm is a correlated ``NOT EXISTS`` inside the stamping
UPDATE, whose PostgreSQL form must refuse and admit exactly as SQLite's does.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.engine.test_follower_retry_and_reclaim import (
    scenario_follower_reclaim_after_an_in_claim_retry,
    scenario_leader_reclaims_a_rotated_follower_item,
    scenario_pending_sink_rotation,
    scenario_ready_claim_race,
    scenario_reclaim_after_upstream_retries_and_downstream_loss,
    scenario_run_completes_over_a_routed_failure,
    scenario_run_is_not_completed_over_a_claim_that_died_mid_row,
)

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as postgres_url:
        yield postgres_url


@pytest.fixture(scope="module")
def run_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One payload root follows the lifetime of this module's Landscape."""
    return tmp_path_factory.mktemp("follower")


@pytest.mark.parametrize("reclaimer", ["same_follower", "other_follower"])
def test_follower_reclaim_after_an_in_claim_retry_on_postgres(run_root: Path, postgres_url: str, reclaimer: str) -> None:
    scenario_follower_reclaim_after_an_in_claim_retry(run_root, reclaimer, db_url=postgres_url)


def test_leader_reclaims_a_rotated_follower_item_on_postgres(run_root: Path, postgres_url: str) -> None:
    scenario_leader_reclaims_a_rotated_follower_item(run_root, db_url=postgres_url)


def test_reclaim_after_upstream_retries_and_downstream_loss_on_postgres(run_root: Path, postgres_url: str) -> None:
    scenario_reclaim_after_upstream_retries_and_downstream_loss(run_root, db_url=postgres_url)


def test_run_completes_over_a_routed_failure_on_postgres(run_root: Path, postgres_url: str) -> None:
    scenario_run_completes_over_a_routed_failure(run_root, db_url=postgres_url)


def test_run_is_not_completed_over_a_claim_that_died_mid_row_on_postgres(run_root: Path, postgres_url: str) -> None:
    scenario_run_is_not_completed_over_a_claim_that_died_mid_row(run_root, db_url=postgres_url)


def test_ready_claim_race_on_postgres(run_root: Path, postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario_ready_claim_race(run_root, monkeypatch, missing_sibling=False, db_url=postgres_url)


@pytest.mark.parametrize("cut", ["before_prepare", "after_prepare"])
def test_pending_sink_rotation_on_postgres(run_root: Path, postgres_url: str, monkeypatch: pytest.MonkeyPatch, cut: str) -> None:
    scenario_pending_sink_rotation(run_root, monkeypatch, cut=cut, db_url=postgres_url)
