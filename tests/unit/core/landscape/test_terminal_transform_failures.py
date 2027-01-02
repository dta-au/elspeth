"""Failure and discard COUNTS derive from terminal outcomes, not transform_errors rows (elspeth-5887fb7928).

Operator ruling 2026-09-23: a token counts as failed or discarded at a node
only when its terminal ``token_outcomes`` row says it failed on a transform
error, and only at the node whose error decided it. ``transform_errors`` rows
record attempts. They stay as evidence and never inflate a count.

Every case runs the four counting readers over one audit state built with the
real recorder writers: the web discard summary, the web failure categories,
and the MCP run summary and error analysis. The end-to-end batch cases
(fail-then-succeed on resume, a genuine discard, a routed batch) live in
``tests/integration/pipeline/test_batch_flush_recovery_and_redaction.py``,
and the ordinary per-row run (one row fails a transform the others complete)
in ``tests/integration/pipeline/test_transform_failure_counts.py``. The
per-row resume twins are here: a per-row crash cannot be resumed end to end,
because the source is still ``loading`` when a row fails.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import Connection

from elspeth.contracts import NodeStateStatus, NodeType
from elspeth.contracts.audit import DISCARD_SINK_NAME, NodeAttempt, TokenRef
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import TransformErrorCategory, TransformErrorReason
from elspeth.contracts.literal_values import literal_values
from elspeth.contracts.transform_failures import TransformFailureRow
from elspeth.core.landscape.completion_failures import read_completion_failures
from elspeth.core.landscape.data_flow import errors as data_flow_errors
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import node_states_table, rows_table, token_outcomes_table, tokens_table, transform_errors_table
from elspeth.core.landscape.terminal_transform_failures import deciding_transform_errors
from elspeth.core.landscape.transform_failure_summary import (
    TRANSFORM_FAILURE_LIMIT,
    TRANSFORM_REASON_TEXT,
    read_transform_failures,
)
from elspeth.mcp.analyzers.reports import get_error_analysis, get_run_summary
from elspeth.web.execution.discard_summary import load_discard_summaries_from_db
from elspeth.web.execution.failure_samples import load_top_failure_categories
from elspeth.web.execution.schemas import DiscardSummary
from tests.fixtures.landscape import (
    RecorderSetup,
    SourceErrors,
    claim_test_work_item,
    leader_coordination_token,
    make_recorder_with_run,
    recorded_read_ordinal,
    register_test_node,
)

_PLUGINS = {"xform": "mapper", "yform": "scorer"}


@dataclass(frozen=True, slots=True)
class _Counts:
    discarded: dict[str | None, int]
    categories: list[tuple[str, str, int]]
    run_summary_transform: int
    analysis_total: int
    analysis_by_plugin: dict[str, int]


def _setup(run_id: str, db: LandscapeDB | None = None) -> RecorderSetup:
    setup = make_recorder_with_run(run_id=run_id, source_node_id="src", db=db)
    for node_id, plugin in _PLUGINS.items():
        register_test_node(setup.data_flow, run_id, node_id, node_type=NodeType.TRANSFORM, plugin_name=plugin)
    return setup


def _token(setup: RecorderSetup, index: int) -> str:
    _row, token = setup.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
        source_node_id="src",
        row_index=index,
        data={"x": index},
        source_row_index=index,
        ingest_sequence=index,
    )
    return token.token_id


def _error(
    setup: RecorderSetup,
    token_id: str,
    node_id: str,
    *,
    reason: TransformErrorCategory,
    destination: str,
    elapsed_seconds: float | None = None,
) -> None:
    """One attempt's transform_errors row, through the real writer."""
    member = leader_coordination_token(setup.factory, setup.run_id).membership
    work_item = claim_test_work_item(setup.factory, member_token=member, token_id=token_id, node_id=node_id)
    details: TransformErrorReason = {"reason": reason}
    if elapsed_seconds is not None:
        details["elapsed_seconds"] = elapsed_seconds
    setup.data_flow.record_transform_error(
        ref=TokenRef(token_id=token_id, run_id=setup.run_id),
        transform_id=node_id,
        row_data={"x": 0},
        error_details=details,
        destination=destination,
        member_token=member,
        work_item=work_item,
    )


def _terminal(setup: RecorderSetup, token_id: str, outcome: TerminalOutcome, path: TerminalPath, *, sink_name: str | None = None) -> None:
    error_hash = None if outcome is TerminalOutcome.SUCCESS else "a" * 16
    setup.data_flow.record_token_outcome_leader(
        coordination_token=leader_coordination_token(setup.factory, setup.run_id),
        ref=TokenRef(token_id=token_id, run_id=setup.run_id),
        outcome=outcome,
        path=path,
        sink_name=sink_name,
        error_hash=error_hash,
    )


def _attempt(setup: RecorderSetup, token_id: str, node_id: str, *, attempt: int, completed: bool) -> None:
    """One attempt of the token at ``node_id``, through the real writer."""
    member = leader_coordination_token(setup.factory, setup.run_id).membership
    step = list(_PLUGINS).index(node_id) + 1
    state = setup.execution.begin_node_state(
        token_id, node_id, step, {"x": 0}, member_token=member, attempt=NodeAttempt(number=attempt, claim_first=0)
    )
    if completed:
        setup.execution.complete_node_state(
            state.state_id, NodeStateStatus.COMPLETED, output_data={"x": 0}, duration_ms=1.0, member_token=member
        )
    else:
        setup.execution.complete_node_state(
            state.state_id, NodeStateStatus.FAILED, duration_ms=1.0, error={"reason": "api_error"}, member_token=member
        )


def _completed_state(setup: RecorderSetup, token_id: str, node_id: str) -> None:
    """A later attempt that got the token past ``node_id``."""
    _attempt(setup, token_id, node_id, attempt=1, completed=True)


def _attempts_at(setup: RecorderSetup, token_id: str, node_id: str) -> list[tuple[int, str]]:
    """Control: the token's attempts at the node as the audit trail holds them, in attempt order."""
    with setup.db.connection() as conn:
        rows = conn.execute(
            select(node_states_table.c.attempt, node_states_table.c.status)
            .where(node_states_table.c.token_id == token_id)
            .where(node_states_table.c.node_id == node_id)
            .order_by(node_states_table.c.attempt)
        ).all()
    return [(row.attempt, row.status) for row in rows]


def _error_created_order(setup: RecorderSetup, token_id: str) -> list[str]:
    """Control: the node order the writer stamped, oldest first, with no tie."""
    with setup.db.connection() as conn:
        rows = conn.execute(
            select(transform_errors_table.c.transform_id, transform_errors_table.c.created_at)
            .where(transform_errors_table.c.token_id == token_id)
            .order_by(transform_errors_table.c.created_at)
        ).all()
    stamps = [row.created_at for row in rows]
    assert len(set(stamps)) == len(stamps), f"control: the attempts need distinct created_at stamps, got {stamps}"
    return [row.transform_id for row in rows]


def _counts(setup: RecorderSetup) -> _Counts:
    summaries = load_discard_summaries_from_db(setup.db, [setup.run_id])
    discarded: dict[str | None, int] = {}
    if setup.run_id in summaries:
        for stage in summaries[setup.run_id].stages:
            if stage.stage == "transform_validation":
                discarded[stage.node_id] = discarded.get(stage.node_id, 0) + stage.count
    categories = [(s.transform_id, s.category, s.count) for s in load_top_failure_categories(setup.db, setup.run_id)]
    run_summary: Any = get_run_summary(setup.db, setup.factory, setup.run_id)
    analysis: Any = get_error_analysis(setup.db, setup.factory, setup.run_id)
    return _Counts(
        discarded=discarded,
        categories=categories,
        run_summary_transform=run_summary["errors"]["transform"],
        analysis_total=analysis["transform_errors"]["total"],
        analysis_by_plugin={group["transform_plugin"]: group["count"] for group in analysis["transform_errors"]["by_transform"]},
    )


_NOTHING_FAILED = _Counts(discarded={}, categories=[], run_summary_transform=0, analysis_total=0, analysis_by_plugin={})


def test_quarantine_alone_does_not_identify_a_source_or_step() -> None:
    setup = _setup("unattributed-quarantine")
    _terminal(setup, _token(setup, 0), TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    with setup.db.connection() as conn:
        report = read_completion_failures(conn, setup.run_id)
    assert report.counts == {("unknown", "step_omitted_row"): 1}
    [row] = report.rows
    assert row.node_id == "unknown"


def test_every_transform_category_has_its_own_explanation() -> None:
    assert set(TRANSFORM_REASON_TEXT) == set(literal_values(TransformErrorCategory))
    assert len(set(TRANSFORM_REASON_TEXT.values())) == len(TRANSFORM_REASON_TEXT)
    assert all(text.strip() and "_" not in text for text in TRANSFORM_REASON_TEXT.values())


def test_transform_failure_rows_use_source_position_and_only_the_deciding_attempt() -> None:
    setup = _setup("selected")
    other = _setup("other", db=setup.db)
    other_token = _token(other, 0)
    _error(other, other_token, "xform", reason="api_error", destination="discard")
    _terminal(other, other_token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    row, token = setup.data_flow.create_row_with_token(
        coordination_token=setup.coordination_token,
        source_node_id="src",
        row_index=1,
        data={"x": 1},
        source_row_index=37,
        ingest_sequence=1,
    )
    _error(setup, token.token_id, "xform", reason="api_error", destination="discard")
    _error(setup, token.token_id, "yform", reason="cancelled_after_partial_work", destination="discard")
    _terminal(setup, token.token_id, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    assert _error_created_order(setup, token.token_id) == ["xform", "yform"]
    with setup.db.read_only_connection() as conn:
        summaries = read_transform_failures(conn, (setup.run_id,))
    assert set(summaries) == {setup.run_id}
    assert summaries[setup.run_id].total == 1
    assert summaries[setup.run_id].rows == (TransformFailureRow(row.row_id, 37, token.token_id, "yform", "cancelled_after_partial_work"),)


def test_transform_failure_rows_exclude_routed_and_superseded_discards() -> None:
    setup = _setup("not-discarded")
    routed, retried = _token(setup, 0), _token(setup, 1)
    _error(setup, routed, "xform", reason="api_error", destination="quarantine")
    _terminal(setup, routed, TerminalOutcome.FAILURE, TerminalPath.ON_ERROR_ROUTED, sink_name="quarantine")
    _error(setup, retried, "xform", reason="missing_field", destination="discard")
    _completed_state(setup, retried, "xform")
    _terminal(setup, retried, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    with setup.db.read_only_connection() as conn:
        discards = read_transform_failures(conn, (setup.run_id,))[setup.run_id]
        failures = read_transform_failures(conn, (setup.run_id,), include_routed=True)[setup.run_id]
    assert discards.total == 0 and discards.rows == ()
    assert failures.total == 1
    assert [row.token_id for row in failures.rows] == [routed]


def test_transform_failure_rows_order_branches_at_one_position_by_node() -> None:
    setup = _setup("branches")
    row, first = setup.data_flow.create_row_with_token(
        coordination_token=setup.coordination_token,
        source_node_id="src",
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        data={"x": 0},
        token_id="a",
    )
    second = setup.data_flow.create_token(row.row_id, token_id="b", coordination_token=setup.coordination_token)
    for token, node in ((first, "yform"), (second, "xform")):
        _error(setup, token.token_id, node, reason="missing_field", destination="discard")
        _terminal(setup, token.token_id, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    with setup.db.read_only_connection() as conn:
        summary = read_transform_failures(conn, (setup.run_id,))[setup.run_id]
    assert summary.total == 2
    assert [(entry.node_id, entry.token_id) for entry in summary.rows] == [("xform", "b"), ("yform", "a")]


@pytest.mark.parametrize(
    "details",
    [
        None,
        "{",
        "[]",
        "{}",
        '{"reason":[]}',
        '{"reason":"not_a_category"}',
        '{"reason":"api_error","reason":"missing_field"}',
        '{"__non_canonical__":true,"reason":"api_error"}',
    ],
)
def test_transform_failure_rows_reject_malformed_audit_details(details: str | None) -> None:
    setup = _setup("bad-details")
    token = _token(setup, 0)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    with setup.db.write_connection() as conn:
        conn.execute(transform_errors_table.update().where(transform_errors_table.c.token_id == token).values(error_details_json=details))
    with setup.db.read_only_connection() as conn:
        summary = read_transform_failures(conn, (setup.run_id,))[setup.run_id]
    assert summary.total == 1
    assert summary.rows == () and not summary.counts
    assert summary.error is not None
    assert summary.error.error_type == "AuditIntegrityError"
    assert summary.error.message == "Invalid transform failure details in the audit record."


def test_transform_failure_rows_name_the_reason_of_details_kept_in_an_envelope() -> None:
    """Details that cannot be written as canonical JSON are replaced by an envelope that keeps the reason."""
    setup = _setup("envelope")
    token = _token(setup, 0)
    _error(setup, token, "xform", reason="batch_failed", destination="discard", elapsed_seconds=float("nan"))
    _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    with setup.db.read_only_connection() as conn:
        assert "__non_canonical__" in conn.execute(select(transform_errors_table.c.error_details_json)).scalar_one()
        summary = read_transform_failures(conn, (setup.run_id,))[setup.run_id]
    assert summary.error is None
    assert [row.reason for row in summary.rows] == ["batch_failed"]


def test_unreadable_routed_failure_does_not_invent_a_discard() -> None:
    setup = _setup("bad-routed-record")
    token = _token(setup, 0)
    _error(setup, token, "xform", reason="api_error", destination="quarantine")
    _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.ON_ERROR_ROUTED, sink_name="quarantine")
    assert load_discard_summaries_from_db(setup.db, [setup.run_id]) == {}
    with setup.db.write_connection() as conn:
        conn.execute(transform_errors_table.update().where(transform_errors_table.c.token_id == token).values(error_details_json="{"))
    summary = load_discard_summaries_from_db(setup.db, [setup.run_id])[setup.run_id]
    assert summary.total == summary.transform_errors == 0 and not summary.stages
    assert summary.transform_details_error is not None
    with setup.db.read_only_connection() as conn:
        cli = read_transform_failures(conn, (setup.run_id,), include_routed=True)[setup.run_id]
    assert cli.total == 1 and cli.error is not None and not cli.rows


def test_invalid_source_position_fails_only_the_reason_list() -> None:
    setup = _setup("bad-position")
    token = _token(setup, 0)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    later = _token(setup, 1)
    _error(setup, later, "yform", reason="missing_field", destination="discard")
    _terminal(setup, later, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    with setup.db.write_connection() as conn:
        conn.execute(rows_table.update().where(rows_table.c.source_row_index == 0).values(source_row_index=-1))
    with setup.db.read_only_connection() as conn:
        summary = read_transform_failures(conn, (setup.run_id,))[setup.run_id]
    assert summary.total == 2 and summary.rows == () and not summary.counts
    assert summary.error is not None
    assert summary.error.message == "Missing or invalid source position in the audit record."


def test_transform_failure_rows_bound_each_run_across_nodes_and_reasons() -> None:
    setup = _setup("bounded")
    other = _setup("second", db=setup.db)
    tail_tokens = {}
    for run in (setup, other):
        for index in reversed(range(7)):
            token = _token(run, index)
            if index == 6:
                tail_tokens[run.run_id] = token
            node = "xform" if index % 2 else "yform"
            reason: TransformErrorCategory = "cancelled_after_partial_work" if index == 6 else "missing_field"
            _error(run, token, node, reason=reason, destination="discard")
            _terminal(run, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    run_ids = (setup.run_id, other.run_id)
    with setup.db.read_only_connection() as conn:
        summaries = read_transform_failures(conn, run_ids)
    web = load_discard_summaries_from_db(setup.db, run_ids)
    for run_id in run_ids:
        summary = summaries[run_id]
        assert summary.total == 7
        assert [row.source_row_index for row in summary.rows] == [0, 1, 2, 3, 4]
        assert web[run_id].transform_errors == web[run_id].total == 7
        stages = web[run_id].model_dump()["stages"]
        assert sum(len(stage["rows"]) for stage in stages) == TRANSFORM_FAILURE_LIMIT
        assert {(stage["node_id"], stage["reason"]): stage["count"] for stage in stages} == {
            ("xform", "missing_field"): 3,
            ("yform", "missing_field"): 3,
            ("yform", "cancelled_after_partial_work"): 1,
        }

    # The display limit must never hide a corrupt deciding record in the tail.
    with setup.db.write_connection() as conn:
        conn.execute(
            transform_errors_table.update()
            .where(transform_errors_table.c.run_id == setup.run_id)
            .where(transform_errors_table.c.token_id == tail_tokens[setup.run_id])
            .values(error_details_json="{}")
        )
    with setup.db.read_only_connection() as conn:
        after = read_transform_failures(conn, run_ids)
    assert after[other.run_id] == summaries[other.run_id]
    broken = after[setup.run_id]
    assert broken.total == summaries[setup.run_id].total == 7
    assert broken.error is not None and not broken.counts and broken.rows == ()
    web_after = load_discard_summaries_from_db(setup.db, run_ids)
    assert web_after[other.run_id] == web[other.run_id]
    unreadable = web_after[setup.run_id]
    assert unreadable.total == unreadable.transform_errors == web[setup.run_id].total == 7
    assert unreadable.stages == () and unreadable.transform_details_error is not None
    assert unreadable.transform_details_error.message == broken.error.message
    with pytest.raises(ValueError, match="cannot include transform stages"):
        DiscardSummary(**{**dict(unreadable), "stages": web[setup.run_id].stages})


def test_a_token_whose_retried_attempt_was_delivered_is_neither_failed_nor_discarded() -> None:
    """Two attempts failed and were recorded, and the resumed third was delivered.

    No node state records the success here, which is the shape of a failed
    batch's non-triggering members. Only the terminal outcome says the token
    did not fail.
    """
    setup = _setup("delivered-after-retry")
    token = _token(setup, 0)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _terminal(setup, token, TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, sink_name="output")

    assert _counts(setup) == _NOTHING_FAILED


def test_error_analysis_keeps_nodes_with_the_same_plugin_separate() -> None:
    setup = _setup("same-plugin")
    register_test_node(setup.data_flow, setup.run_id, "second", node_type=NodeType.TRANSFORM, plugin_name="mapper")
    register_test_node(setup.data_flow, setup.run_id, "other", node_type=NodeType.SOURCE, plugin_name="source")
    for index, transform in enumerate(("xform", "second")):
        token = _token(setup, index)
        _error(setup, token, transform, reason="api_error", destination="discard")
        _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    for source in ("src", "other"):
        SourceErrors(setup.data_flow).record(
            source,
            {},
            "missing field",
            "observed",
            "discard",
            coordination_token=leader_coordination_token(setup.factory, setup.run_id),
        )
    analysis = get_error_analysis(setup.db, setup.factory, setup.run_id)
    assert "error" not in analysis
    assert analysis["transform_errors"]["by_node"] == [
        {"node_id": "second", "transform_plugin": "mapper", "count": 1},
        {"node_id": "xform", "transform_plugin": "mapper", "count": 1},
    ]
    assert analysis["transform_errors"]["by_transform"] == [{"transform_plugin": "mapper", "count": 2}]
    assert analysis["validation_errors"]["by_node"] == [
        {"node_id": "other", "source_plugin": "source", "schema_mode": "observed", "count": 1},
        {"node_id": "src", "source_plugin": "source", "schema_mode": "observed", "count": 1},
    ]
    assert analysis["validation_errors"]["by_source"] == [
        {"source_plugin": "source", "schema_mode": "observed", "count": 2},
    ]


def test_a_token_counts_once_at_the_node_whose_error_decided_it() -> None:
    """An attempt failed at X, a resumed attempt passed X, and the token was then discarded at Y.

    The X row is evidence of an attempt the resume superseded. The token
    failed at Y and only at Y, with Y's category.
    """
    setup = _setup("x-then-y")
    token = _token(setup, 0)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _error(setup, token, "yform", reason="validation_failed", destination="discard")
    _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    assert _error_created_order(setup, token) == ["xform", "yform"]

    assert _counts(setup) == _Counts(
        discarded={"yform": 1},
        categories=[("yform", "validation_failed", 1)],
        run_summary_transform=1,
        analysis_total=1,
        analysis_by_plugin={"scorer": 1},
    )


def test_the_category_is_the_deciding_attempts_not_every_attempts() -> None:
    """Two attempts at one node recorded different categories; the token failed once, under the last."""
    setup = _setup("two-categories")
    token = _token(setup, 0)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _error(setup, token, "xform", reason="validation_failed", destination="discard")
    _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    assert _error_created_order(setup, token) == ["xform", "xform"]

    counts = _counts(setup)
    analysis = get_error_analysis(setup.db, setup.factory, setup.run_id)
    assert "error" not in analysis
    assert analysis["transform_errors"]["sample_details"] == [{"reason": "validation_failed"}]

    assert counts.categories == [("xform", "validation_failed", 1)]
    assert counts.discarded == {"xform": 1}
    assert counts.run_summary_transform == counts.analysis_total == 1


def test_a_per_row_discard_counts_as_discarded_and_a_routed_row_as_failed_only() -> None:
    """The per-row twin of the batch discard/routed pair.

    ``on_error: discard`` ends (FAILURE, QUARANTINED_AT_SOURCE) and is a
    discard. ``on_error: quarantine`` ends (FAILURE, ON_ERROR_ROUTED) at that
    sink. The row failed, but it was routed, not discarded.
    """
    setup = _setup("per-row-twin")
    discarded, routed = _token(setup, 0), _token(setup, 1)
    _error(setup, discarded, "xform", reason="api_error", destination="discard")
    _terminal(setup, discarded, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    _error(setup, routed, "xform", reason="api_error", destination="quarantine")
    _terminal(setup, routed, TerminalOutcome.FAILURE, TerminalPath.ON_ERROR_ROUTED, sink_name="quarantine")

    assert _counts(setup) == _Counts(
        discarded={"xform": 1},
        categories=[("xform", "api_error", 2)],
        run_summary_transform=2,
        analysis_total=2,
        analysis_by_plugin={"mapper": 2},
    )


@pytest.mark.parametrize(
    ("destination", "path", "sink_name", "discarded"),
    [
        ("discard", TerminalPath.QUARANTINED_AT_SOURCE, None, {"xform": 1}),
        ("quarantine", TerminalPath.ON_ERROR_ROUTED, "quarantine", {}),
    ],
    ids=["discard", "routed"],
)
def test_a_failed_token_still_counts_when_other_tokens_completed_the_node(
    destination: str, path: TerminalPath, sink_name: str | None, discarded: dict[str | None, int]
) -> None:
    """The ordinary run: two rows pass X and one row fails there.

    The completed-state exclusion is about THIS token getting past X. Another
    token's completed state at X says nothing about the failed one, so the
    failed token counts once on both on_error arms.
    """
    setup = _setup(f"mixed-node-{destination}")
    passed_first, failed, passed_last = _token(setup, 0), _token(setup, 1), _token(setup, 2)
    for passed in (passed_first, passed_last):
        _completed_state(setup, passed, "xform")
        _terminal(setup, passed, TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, sink_name="output")
    _error(setup, failed, "xform", reason="api_error", destination=destination)
    _terminal(setup, failed, TerminalOutcome.FAILURE, path, sink_name=sink_name)
    with setup.db.connection() as conn:
        completed_at_x = (
            conn.execute(
                select(node_states_table.c.token_id)
                .where(node_states_table.c.node_id == "xform")
                .where(node_states_table.c.status == NodeStateStatus.COMPLETED)
            )
            .scalars()
            .all()
        )
    assert sorted(completed_at_x) == sorted([passed_first, passed_last]), "control: two other tokens COMPLETED the failing node"

    assert _counts(setup) == _Counts(
        discarded=discarded,
        categories=[("xform", "api_error", 1)],
        run_summary_transform=1,
        analysis_total=1,
        analysis_by_plugin={"mapper": 1},
    )


def test_a_token_that_completed_the_node_did_not_fail_there() -> None:
    """A resumed attempt completed X, and a path that writes no transform error then quarantined the token.

    The collector and batch-member quarantines end (FAILURE,
    QUARANTINED_AT_SOURCE) without a transform_errors row. The token's latest
    row is still the superseded X attempt. The completed X state is what
    shows a transform error did not decide this token.
    """
    setup = _setup("completed-then-quarantined")
    token = _token(setup, 0)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _completed_state(setup, token, "xform")
    _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)

    assert _counts(setup) == _NOTHING_FAILED
    analysis = get_error_analysis(setup.db, setup.factory, setup.run_id)
    assert "error" not in analysis and analysis["transform_errors"]["by_node"] == []


_PASSED, _FAILED = True, False


@pytest.mark.parametrize(
    ("destination", "path", "sink_name", "discarded"),
    [
        ("discard", TerminalPath.QUARANTINED_AT_SOURCE, None, {"xform": 1}),
        ("quarantine", TerminalPath.ON_ERROR_ROUTED, "quarantine", {}),
    ],
    ids=["discard", "routed"],
)
def test_a_token_that_passed_the_node_and_failed_there_when_driven_again_counts(
    destination: str, path: TerminalPath, sink_name: str | None, discarded: dict[str | None, int]
) -> None:
    """The row passed X, went back undecided at a stop further on, and failed at X when its stretch was driven again.

    The completed state is from the attempt that was given up. The row's last
    attempt at X failed and its error decided the row, on both on_error arms.
    """
    setup = _setup(f"passed-then-failed-{destination}")
    token = _token(setup, 0)
    _attempt(setup, token, "xform", attempt=0, completed=_PASSED)
    _attempt(setup, token, "xform", attempt=1, completed=_FAILED)
    _error(setup, token, "xform", reason="api_error", destination=destination)
    _terminal(setup, token, TerminalOutcome.FAILURE, path, sink_name=sink_name)
    assert _attempts_at(setup, token, "xform") == [(0, "completed"), (1, "failed")]

    assert _counts(setup) == _Counts(
        discarded=discarded,
        categories=[("xform", "api_error", 1)],
        run_summary_transform=1,
        analysis_total=1,
        analysis_by_plugin={"mapper": 1},
    )


@pytest.mark.parametrize(
    ("attempts", "failed_there"),
    [
        ((_FAILED,), True),
        ((_FAILED, _FAILED), True),
        ((_PASSED, _FAILED), True),
        ((_FAILED, _PASSED, _FAILED), True),
        ((_PASSED,), False),
        ((_FAILED, _PASSED), False),
        ((_PASSED, _FAILED, _PASSED), False),
    ],
)
@pytest.mark.parametrize("recorded_backwards", [False, True])
def test_the_last_attempt_at_the_node_says_whether_the_token_got_past_it(
    attempts: tuple[bool, ...], failed_there: bool, recorded_backwards: bool
) -> None:
    """The token's latest error row is at X and it ended quarantined: did X decide it?

    Only when its last attempt at X did not complete. The attempt number says
    which one is last, not the order in which the states were written.
    """
    setup = _setup(f"last-attempt-{len(attempts)}-{failed_there}-{recorded_backwards}")
    token = _token(setup, 0)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    numbered = list(enumerate(attempts))
    for number, completed in reversed(numbered) if recorded_backwards else numbered:
        _attempt(setup, token, "xform", attempt=number, completed=completed)
    _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)

    expected = (
        _Counts(
            discarded={"xform": 1},
            categories=[("xform", "api_error", 1)],
            run_summary_transform=1,
            analysis_total=1,
            analysis_by_plugin={"mapper": 1},
        )
        if failed_there
        else _NOTHING_FAILED
    )
    assert _counts(setup) == expected


def test_a_token_that_failed_at_two_nodes_over_three_drives_counts_once_at_the_last() -> None:
    """Passed X and Y, went back at a stop; failed at X; driven a third time it passed X and failed at Y.

    The X row is evidence of an attempt that a later one got past. Y decided
    the row, although the row had passed Y once before.
    """
    setup = _setup("two-nodes-three-drives")
    token = _token(setup, 0)
    for node in ("xform", "yform"):
        _attempt(setup, token, node, attempt=0, completed=_PASSED)
    _attempt(setup, token, "xform", attempt=1, completed=_FAILED)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _attempt(setup, token, "xform", attempt=2, completed=_PASSED)
    _attempt(setup, token, "yform", attempt=2, completed=_FAILED)
    _error(setup, token, "yform", reason="validation_failed", destination="discard")
    _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    assert _error_created_order(setup, token) == ["xform", "yform"]

    assert _counts(setup) == _Counts(
        discarded={"yform": 1},
        categories=[("yform", "validation_failed", 1)],
        run_summary_transform=1,
        analysis_total=1,
        analysis_by_plugin={"scorer": 1},
    )


def test_a_token_that_was_delivered_after_a_failed_attempt_and_a_new_drive_did_not_fail() -> None:
    """A retried row, as before: an attempt failed and was recorded, a later one passed, and the row was delivered."""
    setup = _setup("retried-then-delivered")
    token = _token(setup, 0)
    _attempt(setup, token, "xform", attempt=0, completed=_FAILED)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _attempt(setup, token, "xform", attempt=1, completed=_PASSED)
    _terminal(setup, token, TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, sink_name="output")

    assert _counts(setup) == _NOTHING_FAILED


@pytest.mark.parametrize("created_last", ["ix_node_states_token", "ix_node_states_node", "ix_node_states_run"])
def test_the_last_attempt_is_looked_up_by_token_and_node_whatever_order_the_indexes_were_created_in(created_last: str) -> None:
    """Pin the PLAN: each lookup of a token's attempts at a node reads those attempts only.

    A node's id is the same in every run of a pipeline, so a lookup that went
    by the node alone would read the node's whole history, and one that went
    by the run would read every state of the run.
    """
    column = created_last.removeprefix("ix_node_states_")
    db = LandscapeDB.in_memory()
    try:
        with db.write_connection() as conn:
            conn.exec_driver_sql(f"DROP INDEX {created_last}")
            conn.exec_driver_sql(f"CREATE INDEX {created_last} ON node_states ({column}_id)")
        with db.read_only_connection() as conn:
            query = deciding_transform_errors(("run-1",)).compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
            plan = _plan(conn, str(query))
    finally:
        db.close()

    lookups = [detail for _id, _parent, detail in plan if "node_states" in detail or "attempts_at_node" in detail]
    assert len(lookups) == 2, plan
    assert all(detail.startswith("SEARCH") and "(token_id=? AND node_id=?)" in detail for detail in lookups), plan


@pytest.mark.parametrize(
    ("path", "sink_name"),
    [
        (TerminalPath.SINK_DISCARDED, DISCARD_SINK_NAME),
        (TerminalPath.UNROUTED, None),
        (TerminalPath.GATE_ERROR_DISCARDED, None),
    ],
    ids=["sink-discarded", "unrouted", "gate-error-discarded"],
)
def test_a_failure_a_transform_error_did_not_decide_is_not_counted(path: TerminalPath, sink_name: str | None) -> None:
    """A recorded, superseded transform error, then a FAILURE decided elsewhere.

    A sink discard, an unrouted crash and a gate error each fail the token
    somewhere other than X, so none of them is a transform failure at X.
    """
    setup = _setup(f"decided-elsewhere-{path.value}")
    token = _token(setup, 0)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _terminal(setup, token, TerminalOutcome.FAILURE, path, sink_name=sink_name)

    counts = _counts(setup)

    assert counts.categories == []
    assert counts.discarded == {}
    assert counts.run_summary_transform == counts.analysis_total == 0


def test_a_created_at_tie_still_counts_the_token_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two attempts stamped at the same instant: the ``error_id`` tie-break still picks ONE row.

    Error ids are random (``terr_`` plus a generated id), so which attempt
    wins a tie means nothing. That exactly one wins is what keeps the token
    from counting once under each attempt's category.
    """
    setup = _setup("created-at-tie")
    token = _token(setup, 0)
    instant = datetime(2026, 9, 23, tzinfo=UTC)
    monkeypatch.setattr(data_flow_errors, "now", lambda: instant)
    _error(setup, token, "xform", reason="api_error", destination="discard")
    _error(setup, token, "xform", reason="validation_failed", destination="discard")
    _terminal(setup, token, TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
    with setup.db.connection() as conn:
        stamps = conn.execute(select(transform_errors_table.c.created_at).where(transform_errors_table.c.token_id == token)).scalars().all()
    assert len(stamps) == 2 and len(set(stamps)) == 1, f"control: the two attempts must tie on created_at, got {stamps}"

    counts = _counts(setup)

    assert len(counts.categories) == 1, counts.categories
    transform_id, category, count = counts.categories[0]
    assert (transform_id, count) == ("xform", 1)
    assert category in {"api_error", "validation_failed"}
    assert counts.discarded == {"xform": 1}
    assert counts.run_summary_transform == counts.analysis_total == 1


def _plan(conn: Connection, sql: str) -> list[tuple[int, int, str]]:
    """SQLite's EXPLAIN QUERY PLAN rows as (id, parent id, detail)."""
    return [(row[0], row[1], row[3]) for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}")]


@pytest.mark.parametrize(
    "created_last",
    ["ix_transform_errors_run", "ix_transform_errors_token"],
)
def test_the_latest_attempt_is_ranked_in_one_pass_whatever_order_the_indexes_were_created_in(created_last: str) -> None:
    """Pin the PLAN: the runs' error rows are read once, never once per error row.

    A "latest row for this token" subquery correlated on ``run_id`` and
    ``token_id`` gives SQLite two single-column index candidates. With no
    ANALYZE statistics it takes the one created last, and ``create_all``
    creates a table's indexes in set order, which varies per process. Where
    the run index came last, every error row rescanned and sorted the whole
    run: 14.4s for 10k failed tokens on the web run-completion path. Recreating
    one index forces each order, and the control shows the trap is armed.
    """
    column = created_last.removeprefix("ix_transform_errors_")
    db = LandscapeDB.in_memory()
    try:
        with db.write_connection() as conn:
            conn.exec_driver_sql(f"DROP INDEX {created_last}")
            conn.exec_driver_sql(f"CREATE INDEX {created_last} ON transform_errors ({column}_id)")
        with db.read_only_connection() as conn:
            trap = _plan(conn, "SELECT error_id FROM transform_errors WHERE run_id = 'run-1' AND token_id = 'token-1'")
            assert any(created_last in detail for _id, _parent, detail in trap), f"control: the trap is not armed: {trap}"
            query = deciding_transform_errors(("run-1",)).compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
            plan = _plan(conn, str(query))
    finally:
        db.close()

    details = {plan_id: detail for plan_id, _parent, detail in plan}
    parents = {plan_id: parent for plan_id, parent, _detail in plan}

    def ancestors(plan_id: int) -> list[str]:
        chain = []
        while parents[plan_id] in details:
            plan_id = parents[plan_id]
            chain.append(details[plan_id])
        return chain

    reads = [plan_id for plan_id, detail in details.items() if "transform_errors" in detail]
    assert len(reads) == 1, plan
    assert not any(step.startswith("CORRELATED") for step in ancestors(reads[0])), plan


def _collector_member_plans(created_last: str) -> tuple[list[str], list[list[str]]]:
    """Run the member arm over a run with a collector node, and EXPLAIN its state lookup.

    Returns ``(trap, plans)``: the plan of a node-driven read (the control),
    and the plan of each statement the arm executed that reads ``node_states``.
    The state statements are captured as sent, so a rewrite of the arm is
    measured, not a copy of its query.
    """
    from sqlalchemy import event

    from elspeth.core.landscape.terminal_transform_failures import deciding_collector_group_failures

    column = created_last.removeprefix("ix_node_states_")
    setup = _setup("run-1")
    register_test_node(setup.data_flow, "run-1", "collector_x", node_type=NodeType.COLLECTOR, plugin_name="batch_stats")
    db = setup.db
    with db.write_connection() as conn:
        conn.exec_driver_sql(f"DROP INDEX {created_last}")
        conn.exec_driver_sql(f"CREATE INDEX {created_last} ON node_states ({column}_id)")
    token_id = _token(setup, 0)
    _terminal(setup, token_id, TerminalOutcome.FAILURE, TerminalPath.UNROUTED)
    sent: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _executemany: bool) -> None:
        if "node_states" in statement:
            sent.append((statement, parameters))

    with db.read_only_connection() as conn:
        trap = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN SELECT state_id FROM node_states WHERE node_id = 'collector_x'")]
        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            assert deciding_collector_group_failures(conn, ("run-1",)) == ()
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)
        plans = [[row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)] for statement, parameters in sent]
    return trap, plans


@pytest.mark.parametrize("created_last", ["ix_node_states_node", "ix_node_states_token"])
def test_the_collector_member_arm_reaches_node_states_by_token_whatever_order_the_indexes_were_created_in(created_last: str) -> None:
    """Pin the state plan: collector member holds use token probes, never node or run scans.

    Node ids are stable across runs; a node-driven read searches every state
    that node ever recorded (the control). A run-only index also offers a
    run-wide scan. The member arm must search states by ``token_id`` for its
    selected failed outcomes under both node/token index creation orders.
    """
    trap, plans = _collector_member_plans(created_last)

    assert any("ix_node_states_node" in step for step in trap), f"control: a node-driven read uses the node index: {trap}"
    assert len(plans) == 1, plans
    [plan] = plans
    node_state_steps = [step for step in plan if "node_states" in step]
    assert node_state_steps, plan
    assert all(step.startswith("SEARCH node_states USING INDEX") and "token_id=?" in step for step in node_state_steps), plan
    assert not any("ix_node_states_node" in step for step in plan), plan
    assert not any("token_outcomes" in step for step in plan), plan


def _seed_collector_plan_run(setup: RecorderSetup, *, count: int, failed_count: int) -> None:
    """Write a valid run with sparse or dense failed outcomes for member-plan tests."""
    run_id = setup.run_id
    register_test_node(setup.data_flow, run_id, "collector_x", node_type=NodeType.COLLECTOR, plugin_name="batch_stats")
    db = setup.db
    now = datetime.now(UTC)
    with db.write_connection() as conn:
        conn.execute(
            rows_table.insert(),
            [
                {
                    "row_id": f"{run_id}-row-{index}",
                    "run_id": run_id,
                    "source_node_id": "src",
                    "source_row_index": index,
                    "ingest_sequence": index,
                    "source_read_ordinal": recorded_read_ordinal(),
                    "source_data_hash": "a" * 64,
                    "created_at": now,
                }
                for index in range(count)
            ],
        )
        conn.execute(
            tokens_table.insert(),
            [
                {
                    "token_id": f"{run_id}-token-{index}",
                    "row_id": f"{run_id}-row-{index}",
                    "run_id": run_id,
                    "created_at": now,
                }
                for index in range(count)
            ],
        )
        conn.execute(
            node_states_table.insert(),
            [
                {
                    "state_id": f"{run_id}-state-{index}",
                    "token_id": f"{run_id}-token-{index}",
                    "run_id": run_id,
                    "node_id": "collector_x",
                    "step_index": 0,
                    "attempt": 0,
                    "claim_first_attempt": 0,
                    "status": NodeStateStatus.FAILED.value if index < failed_count else NodeStateStatus.COMPLETED.value,
                    "input_hash": "a" * 64,
                    "started_at": now,
                    "error_json": '{"type":"PluginContractViolation"}' if index < failed_count else None,
                }
                for index in range(count)
            ],
        )
        conn.execute(
            token_outcomes_table.insert(),
            [
                {
                    "outcome_id": f"{run_id}-outcome-{index}",
                    "run_id": run_id,
                    "token_id": f"{run_id}-token-{index}",
                    "outcome": TerminalOutcome.FAILURE.value if index < failed_count else TerminalOutcome.SUCCESS.value,
                    "path": TerminalPath.UNROUTED.value if index < failed_count else TerminalPath.DEFAULT_FLOW.value,
                    "completed": 1,
                    "recorded_at": now,
                }
                for index in range(count)
            ],
        )
        conn.exec_driver_sql("ANALYZE")


def test_collector_member_state_lookup_stays_token_bound_after_analyze() -> None:
    """A run-wide state index must not turn five failed tokens into a scan of every state in the run."""
    from sqlalchemy import event

    from elspeth.core.landscape.terminal_transform_failures import deciding_collector_group_failures

    setup = _setup("run-1")
    _seed_collector_plan_run(setup, count=2_000, failed_count=5)
    db = setup.db
    sent: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _executemany: bool) -> None:
        if statement.startswith("SELECT"):
            sent.append((statement, parameters))

    with db.read_only_connection() as conn:
        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            assert deciding_collector_group_failures(conn, ("run-1",)) == ()
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)
        assert len(conn.execute(select(token_outcomes_table.c.outcome_id).where(token_outcomes_table.c.outcome == "failure")).all()) == 5
        negative = [
            row[3]
            for row in conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN SELECT node_states.state_id FROM node_states INDEXED BY ix_node_states_run "
                "JOIN token_outcomes ON token_outcomes.run_id = node_states.run_id AND token_outcomes.token_id = node_states.token_id "
                "WHERE token_outcomes.run_id = 'run-1' AND token_outcomes.outcome = 'failure'"
            )
        ]
        state_statements = [(statement, parameters) for statement, parameters in sent if "node_states" in statement]
        assert len(state_statements) == 1, sent
        statement, parameters = state_statements[0]
        plan = [row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)]
    db.close()

    assert any("SEARCH node_states USING INDEX ix_node_states_run (run_id=?)" in step for step in negative), negative
    assert "FROM node_states" in statement and "JOIN" not in statement, statement
    assert "node_states.run_id =" not in statement, statement
    assert any("SEARCH node_states USING INDEX ix_node_states_token (token_id=?)" in step for step in plan), plan


def test_collector_member_state_batches_keep_all_failed_states_and_run_pairs() -> None:
    """Large failure sets stay within SQL parameter bounds and retain repeated FAILED states for one token."""
    from sqlalchemy import event

    from elspeth.core.landscape.terminal_transform_failures import deciding_collector_group_failures

    first = _setup("run-1")
    _seed_collector_plan_run(first, count=1_001, failed_count=1_001)
    second = _setup("run-2", db=first.db)
    _seed_collector_plan_run(second, count=2, failed_count=1)
    with first.db.write_connection() as conn:
        conn.execute(
            node_states_table.insert().values(
                state_id="run-1-second-failed-state",
                token_id="run-1-token-0",
                run_id="run-1",
                node_id="collector_x",
                step_index=0,
                attempt=1,
                claim_first_attempt=0,
                status=NodeStateStatus.FAILED.value,
                input_hash="a" * 64,
                started_at=datetime.now(UTC),
                error_json='{"type":"PluginContractViolation"}',
            )
        )
        conn.exec_driver_sql("ANALYZE")

    sent: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _executemany: bool) -> None:
        if statement.startswith("SELECT") and "FROM node_states" in statement:
            sent.append((statement, parameters))

    with first.db.read_only_connection() as conn:
        event.listen(first.db.engine, "before_cursor_execute", capture)
        try:
            assert deciding_collector_group_failures(conn, ("run-1", "run-2")) == ()
        finally:
            event.remove(first.db.engine, "before_cursor_execute", capture)
        assert len(sent) == 3, sent
        assert all(len(parameters) <= 501 for _statement, parameters in sent), sent
        state_rows = [row for statement, parameters in sent for row in conn.exec_driver_sql(statement, parameters)]
    first.db.close()

    assert len(state_rows) == 1_003
    assert {(row.run_id, row.token_id) for row in state_rows} == {
        *(("run-1", f"run-1-token-{index}") for index in range(1_001)),
        ("run-2", "run-2-token-0"),
    }
    assert sum(row.token_id == "run-1-token-0" for row in state_rows) == 2
