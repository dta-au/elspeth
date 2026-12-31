"""Check live coalesce counts before the final result adopts the audit totals."""

import threading
from pathlib import Path

import pytest

from elspeth.contracts.run_result import RunResult
from elspeth.engine.orchestrator import run_lifecycle
from elspeth.engine.orchestrator.types import ExecutionCounters
from tests.integration.pipeline.test_nested_loss_stop_and_crash import (
    _DOCS,
    _both_collector_items,
    _build,
    _install_best_effort_scope,
    _loses_item,
)
from tests.integration.pipeline.test_stop_probe_sweep import Loses, _run, _status


@pytest.mark.parametrize(
    ("loses", "expected_groups"),
    [pytest.param(_both_collector_items, 3, id="all-lost"), pytest.param(_loses_item(2), 0, id="survivor")],
)
def test_eof_aggregation_counts_each_failed_outer_coalesce_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loses: Loses, expected_groups: int
) -> None:
    # The aggregation releases three documents together. Earlier groups can
    # settle inside the flush while the last settles in the next intake pass.
    shape = _install_best_effort_scope(monkeypatch, late_sibling=False, loses=loses)
    env = _build(tmp_path, shape, docs=[dict(_DOCS[0], id=index) for index in range(1, 4)])
    observed: list[tuple[int, int]] = []
    check_parity = run_lifecycle.assert_terminal_counter_parity

    def observe_parity(*, live: RunResult, audit: ExecutionCounters, run_id: str) -> None:
        check_parity(live=live, audit=audit, run_id=run_id)
        observed.append((live.rows_coalesce_failed, audit.rows_coalesce_failed))

    monkeypatch.setattr(run_lifecycle, "assert_terminal_counter_parity", observe_parity)
    try:
        _run(env, threading.Event())
        assert _status(env) == "completed_with_failures"
        assert observed == [(expected_groups, expected_groups)]
    finally:
        env["db"].close()
