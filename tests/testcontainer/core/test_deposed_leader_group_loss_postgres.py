"""A deposed leader commits no group loss, on PostgreSQL.

The loss a leader stages as already applied is written with its claim's
disposition, or with its own barrier completion outside a claim. Both writes
are refused once another worker holds the seat. SQLite serialises writers, so
the same proofs there say nothing about PostgreSQL's row locks; these run the
identical checks against a real server.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tests.fixtures.landscape import make_recorder_with_run
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.engine import test_adr030_slice3_intake as intake
from tests.unit.engine.test_processor import _TEST_LEADER_WORKER_ID

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def made() -> Iterator[tuple[LandscapeDB, RecorderFactory]]:
    """A PostgreSQL database holding run "test-run", led by the test leader."""
    with postgres_test_target(driver="psycopg") as postgres_url:
        db = LandscapeDB.from_url(postgres_url)
        try:
            assert db.engine.dialect.name == "postgresql"
            setup = make_recorder_with_run(
                run_id="test-run",
                source_node_id="source-0",
                source_plugin_name="test-source",
                leader_worker_id=_TEST_LEADER_WORKER_ID,
                db=db,
            )
            yield db, setup.factory
        finally:
            db.close()


@pytest.mark.parametrize("deposed", [False, True])
def test_a_deposed_leader_commits_no_loss_with_its_claim(made: tuple[LandscapeDB, RecorderFactory], deposed: bool) -> None:
    intake.TestGroupLossHandOff().check_no_loss_with_the_claim(deposed, made)


@pytest.mark.parametrize("deposed", [False, True])
def test_a_deposed_leader_commits_no_loss_outside_a_claim(made: tuple[LandscapeDB, RecorderFactory], deposed: bool) -> None:
    intake.TestGroupLossHandOff().check_no_loss_outside_a_claim(deposed, made)
