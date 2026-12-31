"""Collector restart must use every disposition even when diagnostics are sampled."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
from elspeth.contracts.enums import TerminalPath
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.checkpoint.recovery import group_binding_view_from_graph
from elspeth.core.landscape.schema import (
    group_records_table,
    node_states_table,
    token_outcomes_table,
    token_parents_table,
)
from elspeth.engine._error_hash import compute_error_hash
from elspeth.plugins.transforms import batch_replicate
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested
from tests.integration.pipeline.test_collector_failure_verdict import _Crash, _inject
from tests.integration.pipeline.test_collector_release_restart import _interrupt_release
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run, _status, _undecided_tokens, _writes

# The plugin unit tests exercise the real width and larger inputs. Scale only
# this producer's sample so restart still crosses the boundary in a few rows.
_WIDTH = 3
_SHAPE = "replicate-evidence"
# A single source document keeps the EOF checkpoint small. Its expansion
# supplies the whole batch, including a survivor between invalid members.
_PIPELINE = (
    nested._HEAD.partition("gates:")[0]
    + """
transforms:
  - name: explode
    plugin: json_explode
    input: fork_input
    on_success: pages
    on_error: discard
    options:
      array_field: items
      output_field: copies
      schema: {{mode: observed}}
collectors:
  - name: stitch
    plugin: batch_replicate
    input: pages
    on_success: out
    options:
      copies_field: copies
      include_copy_index: true
      schema: {{mode: observed}}"""
    + nested._INNER_SCOPE_DECLARED
)


@pytest.mark.parametrize("mixed", [False, True], ids=["all-failed", "mixed"])
@pytest.mark.parametrize("invalid", [_WIDTH, _WIDTH + 1], ids=["at-limit", "over-limit"])
def test_restart_preserves_replicate_diagnostics_and_dispositions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: int, mixed: bool
) -> None:
    monkeypatch.setattr(
        batch_replicate, "DEFAULT_CREDENTIAL_TRAVERSAL_POLICY", replace(DEFAULT_CREDENTIAL_TRAVERSAL_POLICY, max_width=_WIDTH)
    )
    items = [0] * invalid
    if mixed:
        items.insert(1, 1)
    excluded = [i for i, copies in enumerate(items) if not copies]
    monkeypatch.setitem(nested._SHAPES, _SHAPE, (_PIPELINE, _writes("never")))
    env = nested._build(tmp_path, _SHAPE, docs=[{"items": items}])
    groups, parents, outcomes = group_records_table.c, token_parents_table.c, token_outcomes_table.c
    states = node_states_table.c
    try:
        if mixed:
            _interrupt_release(env, monkeypatch, "before-terminals")
        else:
            with monkeypatch.context() as fault:
                _inject(fault, "after_verdict")
                with pytest.raises(_Crash, match="after the verdict committed"):
                    _run(env, threading.Event())
        node_id = group_binding_view_from_graph(env["graph"]).collector_closer_nodes["stitch"]
        with env["db"].connection() as conn:
            group_id, opener = conn.execute(select(groups.group_id, groups.opener_token_id).where(groups.closes_group_id.is_(None))).one()
            members = (
                conn.execute(select(parents.token_id).where(parents.parent_token_id == opener).order_by(parents.ordinal)).scalars().all()
            )
            assert len(members) == len(items)
            flush = select(states.state_id, states.success_reason_json, states.error_json).where(
                states.node_id == node_id, states.token_id == opener
            )
            saved = conn.execute(flush).one()
            decisions = select(outcomes.token_id, outcomes.path, outcomes.error_hash).where(
                outcomes.token_id.in_(members), outcomes.completed == 1
            )
            quarantines = {
                (members[i], TerminalPath.QUARANTINED_AT_SOURCE, compute_error_hash(f"quarantined_in_group:{group_id}:{i}"))
                for i in excluded
            }
            if mixed:
                metadata = json.loads(saved.success_reason_json)["metadata"]
                assert metadata["quarantined_indices"] == excluded
                assert metadata["quarantined_count"] == invalid
                assert metadata["quarantined"] == [
                    {"field": "copies", "reason": "invalid_copies", "row_index": i} for i in excluded[:_WIDTH]
                ]
                if invalid > _WIDTH:
                    assert metadata["quarantined_omitted"] == invalid - _WIDTH
                else:
                    assert "quarantined_omitted" not in metadata
                assert set(conn.execute(decisions)) == quarantines
            else:
                reason = json.loads(saved.error_json)["context"]
                assert reason["reason"] == "all_rows_failed"
                assert reason["batch_size"] == invalid
                assert reason["row_errors"] == [{"row_index": i, "reason": "invalid_copies"} for i in excluded[:_WIDTH]]
                if invalid > _WIDTH:
                    assert reason["row_errors_omitted"] == invalid - _WIDTH
                else:
                    assert "row_errors_omitted" not in reason
                assert not conn.execute(decisions).all()
    finally:
        env["db"].close()

    def never_reprocess(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("Resume must consume the durable collector verdict")

    monkeypatch.setattr(batch_replicate.BatchReplicate, "process", never_reprocess)
    env = nested._build(tmp_path, _SHAPE, purpose=SinkEffectExecutionPurpose.RESUME)
    try:
        assert _resume(env) is None
        assert _status(env) == ("completed_with_failures" if mixed else "failed")
        assert not _undecided_tokens(env)
        with env["db"].connection() as conn:
            assert conn.execute(flush).one() == saved
            final = conn.execute(decisions).all()
            assert len(final) == len(items)
            if mixed:
                assert set(final) == quarantines | {(members[1], TerminalPath.COALESCED, None)}
            else:
                assert {(row.token_id, row.path) for row in final} == {(member, TerminalPath.UNROUTED) for member in members}
        sink = tmp_path / "out.jsonl"
        rows = [json.loads(line) for line in sink.read_text().splitlines()] if sink.exists() else []
        assert [(row["item_index"], row["copy_index"]) for row in rows] == ([(1, 0)] if mixed else [])
    finally:
        env["db"].close()
