"""Compare what a run recorded as delivered with what its output files hold."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from sqlalchemy import select

from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import rows_table, token_outcomes_table, tokens_table


def assert_delivered_rows_are_in_the_files_once(
    database: Path, *, row_names: Sequence[str], held: Mapping[str, Sequence[str]], undelivered: int = 0
) -> None:
    """Each output holds exactly the rows whose recorded end names it, each once.

    ``row_names`` gives the name of each source row in source order and ``held``
    the names in each output's file. Two runs with the same fault agree with each
    other, so the audit record of the same run is the measure, not another run.
    """
    db = LandscapeDB.from_url(f"sqlite:///{database}", create_tables=False)
    try:
        with db.connection() as conn:
            ends = conn.execute(
                select(rows_table.c.row_index, token_outcomes_table.c.outcome, token_outcomes_table.c.sink_name)
                .join(tokens_table, tokens_table.c.row_id == rows_table.c.row_id)
                .join(token_outcomes_table, token_outcomes_table.c.token_id == tokens_table.c.token_id)
                .where(token_outcomes_table.c.completed == 1)
            ).all()
    finally:
        db.close()
    assert sorted(end.row_index for end in ends) == list(range(len(row_names))), "each row has one recorded end"
    delivered: dict[str, list[str]] = {output: [] for output in held}
    for end in ends:
        if end.outcome != "failure":
            delivered[end.sink_name].append(row_names[end.row_index])
    assert {output: sorted(names) for output, names in held.items()} == {output: sorted(names) for output, names in delivered.items()}
    assert sum(end.outcome == "failure" for end in ends) == undelivered
