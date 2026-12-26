"""A worker that joins a run sends a row its gate cannot judge where ``on_error`` says, and goes on."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.schema import node_states_table, token_outcomes_table, token_work_items_table
from tests.e2e.recovery.test_follower_join_and_drain import _run_real_follower

_FAILED = "gate expression evaluation failed"


@pytest.mark.timeout(120)
@pytest.mark.parametrize("on_error", ["discard", "output"])
@pytest.mark.parametrize(
    ("condition", "routes", "value", "reason"),
    [
        ("100 / (row['value'] - 20) > 1", '{"true": output, "false": output}', 20, f"{_FAILED}: division by zero"),
        ("row['value']", '{"a": output, "b": output}', "zzz", f"{_FAILED}: the result is not one of the gate's routes"),
        ("row['value']", '{"a": output, "b": output}', 20, f"{_FAILED}: the result is neither a boolean nor a text"),
    ],
    ids=["division", "unknown_route", "number_as_route"],
)
def test_a_joined_worker_settles_the_failed_row_and_drains(
    tmp_path: Path, condition: str, routes: str, value: object, reason: str, on_error: str
) -> None:
    db, _run_id, token_id, _plugins, output_path = _run_real_follower(
        tmp_path,
        processing_yaml=f"""
gates:
  - name: check
    input: processing
    condition: "{condition}"
    routes: {routes}
    on_error: {on_error}
""",
        row_data={"id": 2, "value": value},
    )
    try:
        with db.engine.connect() as conn:
            item = conn.execute(
                select(token_work_items_table.c.status, token_work_items_table.c.pending_sink_name).where(
                    token_work_items_table.c.token_id == token_id
                )
            ).one()
            errors = conn.execute(
                select(node_states_table.c.error_json).where(
                    node_states_table.c.token_id == token_id, node_states_table.c.status == "failed"
                )
            ).scalars()
            assert [json.loads(error)["exception"] for error in errors] == [reason]
            ends = conn.execute(
                select(token_outcomes_table.c.outcome, token_outcomes_table.c.path).where(token_outcomes_table.c.token_id == token_id)
            ).all()
        if on_error == "discard":
            assert (item.status, item.pending_sink_name) == (TokenWorkStatus.FAILED.value, None)
            assert [tuple(end) for end in ends] == [("failure", "gate_error_discarded")]
        else:
            # The leader writes it; a joined worker hands it over.
            assert (item.status, item.pending_sink_name) == (TokenWorkStatus.PENDING_SINK.value, "output")
            assert ends == []
        # Row 1 is the leader's; the joined worker itself writes nothing.
        written = output_path.read_text(encoding="utf-8") if output_path.exists() else ""
        assert '"id": 2' not in written and '"id":2' not in written
    finally:
        db.close()
