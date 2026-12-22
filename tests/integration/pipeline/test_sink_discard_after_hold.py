"""A sink that rejects some rows after a holding step released them.

A token that a passthrough aggregation held and released still carries that
hold's BUFFERED outcome when it reaches the sink. A row the sink rejects must
then be discarded (or diverted to the failure sink) exactly as a row that was
never held, and every other row must be written.
"""

from __future__ import annotations

import threading
from collections import Counter
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.enums import RunStatus
from elspeth.core.landscape.schema import token_outcomes_table
from tests.integration.pipeline.test_sequential_holds_resume import DOCS, build, pipeline_body, run

# Rows 2 and 4 of the five get a label the sink's ASCII encoding rejects.
_REJECTED = 2


def _label(field: str, rejected: tuple[int, int]) -> str:
    def transform(name: str, source: str, target: str) -> str:
        return f"""
  - name: {name}
    plugin: value_transform
    input: {source}
    on_success: {target}
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations:
        - target: label
          expression: "'caf\\u00e9' if row['{field}'] in {list(rejected)} else 'plain'"
"""

    return transform


def _ascii_sink(on_write_failure: str):
    def sinks(root: Path) -> str:
        failure_sink = f"""
  rejected:
    plugin: json
    on_write_failure: discard
    options:
      path: {root / "rejected.jsonl"}
      format: jsonl
      schema: {{mode: observed}}
"""
        return f"""
  out:
    plugin: csv
    on_write_failure: {on_write_failure}
    options:
      path: {root / "out.csv"}
      encoding: ascii
      schema: {{mode: observed}}
{failure_sink if on_write_failure == "rejected" else ""}"""

    return sinks


# Steps before the sink, the field the label reads and its two rejected values.
_SHAPES: dict[str, tuple[tuple[str, ...], bool, str, tuple[int, int]]] = {
    # the reported shape: nothing but one passthrough aggregation before the sink
    "passthrough": (("passthrough",), False, "v", (20, 40)),
    "two-passthrough": (("passthrough", "passthrough"), True, "v", (20, 40)),
    # a coalesce or a collector hands the sink a new token made from rows a passthrough aggregation released
    "passthrough-then-coalesce": (("passthrough", "coalesce"), True, "v", (20, 40)),
    "passthrough-then-collector": (("passthrough", "collector"), True, "mean", (52, 54)),
    "transform": (("transform",), True, "v", (20, 40)),
}


@pytest.mark.parametrize("on_write_failure", ["discard", "rejected"])
@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_a_sink_rejects_some_rows_that_a_holding_step_released(tmp_path: Path, shape: str, on_write_failure: str) -> None:
    kinds, eof_buffer, field, rejected = _SHAPES[shape]
    body = pipeline_body(kinds, eof_buffer=eof_buffer, finish=_label(field, rejected))
    env = build(tmp_path, body, sinks=_ascii_sink(on_write_failure))
    try:
        result = run(env, threading.Event())
        with env["db"].connection() as conn:
            outcomes = Counter(
                (str(outcome), str(path))
                for outcome, path in conn.execute(
                    select(token_outcomes_table.c.outcome, token_outcomes_table.c.path).where(token_outcomes_table.c.completed == 1)
                )
            )
    finally:
        env["db"].close()
    written = (tmp_path / "out.csv").read_text().splitlines()[1:]
    assert len(written) == (len(DOCS) - _REJECTED)
    assert all("plain" in line for line in written)
    if on_write_failure == "discard":
        assert result.status is RunStatus.COMPLETED_WITH_FAILURES
        assert outcomes[("failure", "sink_discarded")] == _REJECTED
        assert result.rows_failed == _REJECTED
    else:
        diverted = (tmp_path / "rejected.jsonl").read_text().splitlines()
        assert len(diverted) == _REJECTED
        assert all("caf" in line for line in diverted)
        assert outcomes[("failure", "sink_discarded")] == 0
    assert result.rows_succeeded == (len(DOCS) - _REJECTED)
