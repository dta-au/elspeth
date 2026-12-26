"""A write of more rows than a PostgreSQL driver sends in one page is complete, and is counted as complete.

psycopg2 gets an INSERT of many rows in pages of 1,000 and reports the row
count of the last page only. psycopg reports none.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from sqlalchemy import func, select
from tests.fixtures.landscape import leader_coordination_token
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.cli.test_a_row_that_does_not_fit_its_output import _OBSERVED, _settings
from tests.testcontainer.core.test_batch_membership_postgres import _seed
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import BatchStatus
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.execution.batches import add_batch_member_guarded
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import batch_members_table, node_states_table, nodes_table, runs_table

pytestmark = pytest.mark.testcontainer

# One row more than a page.
_ROWS = 1_001


@pytest.fixture(params=["psycopg2", "psycopg"])
def postgres_url(request: pytest.FixtureRequest) -> Iterator[str]:
    with postgres_test_target(driver=request.param) as url:
        # The schema owner initializes the Landscape; the CLI runtime is DML-only.
        LandscapeDB.from_url(url).close()
        yield url


def test_an_output_takes_more_rows_than_one_page_in_one_write(tmp_path: Path, postgres_url: str) -> None:
    root = tmp_path / "run"
    settings = _settings(root, [{"id": number} for number in range(_ROWS)], _OBSERVED)
    config = yaml.safe_load(settings.read_text(encoding="utf-8"))
    config["landscape"] = {"url": postgres_url, "backend": "postgresql"}
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code == 0, result.output
    written = [json.loads(line)["id"] for line in (root / "out.jsonl").read_text(encoding="utf-8").splitlines()]
    assert written == list(range(_ROWS))
    with LandscapeDB.from_url(postgres_url, create_tables=False) as db, db.connection() as conn:
        assert conn.execute(select(runs_table.c.status)).scalar_one() == "completed"
        at_the_output = (
            select(func.count(), func.count(node_states_table.c.token_id.distinct()))
            .select_from(node_states_table.join(nodes_table, nodes_table.c.node_id == node_states_table.c.node_id))
            .where(nodes_table.c.node_type == "sink", node_states_table.c.status == "completed")
        )
        assert tuple(conn.execute(at_the_output).one()) == (_ROWS, _ROWS)


def test_the_retry_of_a_batch_keeps_more_members_than_one_page(postgres_url: str) -> None:
    with LandscapeDB.from_url(postgres_url, create_tables=False) as db:
        factory = RecorderFactory(db)
        leader, batch_id, first_token = _seed(factory, suffix="many")
        tokens = [first_token]
        for number in range(1, _ROWS):
            _row, token = factory.data_flow.create_row_with_token(
                coordination_token=leader_coordination_token(factory, leader.run_id),
                source_node_id="source-many",
                row_index=number,
                data={"value": number},
                source_row_index=number,
                ingest_sequence=number,
            )
            tokens.append(token.token_id)
        with fenced_leader_transaction(
            db.engine, token=leader, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, verb="test_many_members"
        ) as conn:
            for ordinal, token_id in enumerate(tokens):
                add_batch_member_guarded(conn, batch_id=batch_id, token_id=token_id, ordinal=ordinal, expected_run_id=leader.run_id)
        factory.execution.update_batch_status(batch_id, BatchStatus.EXECUTING, coordination_token=leader)
        factory.execution.complete_batch(batch_id, BatchStatus.FAILED, coordination_token=leader)

        retried = factory.execution.retry_batch(batch_id, coordination_token=leader)

        with db.connection() as conn:
            members = conn.execute(
                select(batch_members_table.c.token_id)
                .where(batch_members_table.c.batch_id == retried.batch_id)
                .order_by(batch_members_table.c.ordinal)
            ).scalars()
            assert list(members) == tokens
