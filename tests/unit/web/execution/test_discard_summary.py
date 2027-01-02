"""Tests for web discard summaries under ADR-019 token outcomes."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from elspeth.contracts import ExecutionError, NodeStateStatus, NodeType
from elspeth.contracts.audit import DISCARD_SINK_NAME, FIRST_NODE_ATTEMPT, NodeAttempt, TokenRef
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import transform_errors_table, validation_errors_table
from elspeth.web.execution.discard_summary import load_discard_summaries_from_db
from tests.fixtures import landscape
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import RecorderSetup, claim_test_work_item, leader_member_token, make_recorder_with_run, register_test_node


def test_discard_summary_counts_discard_path_with_no_sink_state_unattributed() -> None:
    """A discard outcome with no failed sink state still counts, unattributed.

    Attribution is an outer join precisely so a discard the engine recorded
    without its primary anchor cannot vanish from the total, which the
    ``DiscardSummary`` stage/category balance check would then reject.
    """
    setup = make_recorder_with_run(run_id="discard-summary-run", source_node_id="source-0")
    _row, token = setup.data_flow.create_row_with_token(
        coordination_token=setup.coordination_token,
        source_node_id=setup.source_node_id,
        row_index=0,
        data={"id": "drop-me"},
        source_row_index=0,
        ingest_sequence=0,
    )
    setup.data_flow.record_token_outcome_leader(
        coordination_token=setup.coordination_token,
        ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.SINK_DISCARDED,
        sink_name=DISCARD_SINK_NAME,
        error_hash="a" * 16,
    )

    summaries = load_discard_summaries_from_db(setup.db, [setup.run_id])

    assert summaries[setup.run_id].total == 1
    assert summaries[setup.run_id].sink_discards == 1
    assert [stage.model_dump() for stage in summaries[setup.run_id].stages] == [
        {
            "stage": "sink_discard",
            "node_id": None,
            "count": 1,
        }
    ]


def test_discard_summary_names_the_sink_node_that_discarded() -> None:
    """The sink_discard stage names its node, as every other stage does."""
    setup = make_recorder_with_run(run_id="sink-discard-attribution-run", source_node_id="source-0")
    sink_id = register_test_node(
        setup.data_flow,
        setup.run_id,
        "sink_announcement_safe",
        node_type=NodeType.SINK,
        plugin_name="text",
    )
    _row, token = setup.data_flow.create_row_with_token(
        coordination_token=setup.coordination_token,
        source_node_id=setup.source_node_id,
        row_index=0,
        data={"llm_response": "line one\nline two"},
        source_row_index=0,
        ingest_sequence=0,
    )
    node_state = setup.execution.begin_node_state(
        token.token_id,
        sink_id,
        0,
        {"llm_response": "line one\nline two"},
        member_token=setup.coordination_token.membership,
    )
    setup.execution.complete_node_state(
        node_state.state_id,
        NodeStateStatus.FAILED,
        member_token=setup.coordination_token.membership,
        duration_ms=1.0,
        error=ExecutionError(
            exception="Text values cannot contain CR or LF record separators",
            exception_type="SinkDiscard",
            phase="write",
        ),
    )
    setup.data_flow.record_token_outcome_leader(
        coordination_token=setup.coordination_token,
        ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.SINK_DISCARDED,
        sink_name=DISCARD_SINK_NAME,
        error_hash="c" * 16,
    )

    summary = load_discard_summaries_from_db(setup.db, [setup.run_id])[setup.run_id]

    assert summary.total == 1
    assert summary.sink_discards == 1
    assert [stage.model_dump() for stage in summary.stages] == [
        {
            "stage": "sink_discard",
            "node_id": "sink_announcement_safe",
            "count": 1,
        }
    ]


def test_discard_summary_does_not_double_count_a_token_failed_at_two_sinks() -> None:
    """One discarded token counts once however many failed sink states it has.

    This is the whole reason attribution uses a correlated scalar subquery
    rather than a join: a join emits one row per failed sink state, which would
    push the sink_discard stage total past ``sink_discards`` and trip
    ``DiscardSummary``'s balance check.
    """
    setup = make_recorder_with_run(run_id="sink-discard-fanout-run", source_node_id="source-0")
    _row, token = setup.data_flow.create_row_with_token(
        coordination_token=setup.coordination_token,
        source_node_id=setup.source_node_id,
        row_index=0,
        data={"payload": "x"},
        source_row_index=0,
        ingest_sequence=0,
    )
    for step_index, sink_name in enumerate(("sink_first", "sink_second")):
        sink_id = register_test_node(
            setup.data_flow,
            setup.run_id,
            sink_name,
            node_type=NodeType.SINK,
            plugin_name="text",
        )
        node_state = setup.execution.begin_node_state(
            token.token_id, sink_id, step_index, {"payload": "x"}, member_token=setup.coordination_token.membership
        )
        setup.execution.complete_node_state(
            node_state.state_id,
            NodeStateStatus.FAILED,
            member_token=setup.coordination_token.membership,
            duration_ms=1.0,
            error=ExecutionError(exception="sink refused the row", exception_type="SinkDiscard", phase="write"),
        )
    setup.data_flow.record_token_outcome_leader(
        coordination_token=setup.coordination_token,
        ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.SINK_DISCARDED,
        sink_name=DISCARD_SINK_NAME,
        error_hash="d" * 16,
    )

    summary = load_discard_summaries_from_db(setup.db, [setup.run_id])[setup.run_id]

    # The balance check inside DiscardSummary would already have rejected an
    # inflated stage total, so reaching this assertion is itself the evidence.
    assert summary.total == 1
    assert summary.sink_discards == 1
    assert sum(stage.count for stage in summary.stages if stage.stage == "sink_discard") == 1


def test_discard_summary_counts_gate_evaluation_error_discard_by_gate_node() -> None:
    setup = make_recorder_with_run(run_id="gate-error-discard-summary-run", source_node_id="source-0")
    gate_id = register_test_node(
        setup.data_flow,
        setup.run_id,
        "threshold",
        node_type=NodeType.GATE,
        plugin_name="config_gate",
    )
    _row, token = setup.data_flow.create_row_with_token(
        coordination_token=setup.coordination_token,
        source_node_id=setup.source_node_id,
        row_index=0,
        data={"amount": "250.00"},
        source_row_index=0,
        ingest_sequence=0,
    )
    node_state = setup.execution.begin_node_state(
        token.token_id,
        gate_id,
        0,
        {"amount": "250.00"},
        member_token=setup.coordination_token.membership,
    )
    setup.execution.complete_node_state(
        node_state.state_id,
        NodeStateStatus.FAILED,
        member_token=setup.coordination_token.membership,
        duration_ms=1.0,
        error=ExecutionError(
            exception="gate expression evaluation failed: incompatible runtime types",
            exception_type="ExpressionEvaluationError",
        ),
    )
    setup.data_flow.record_token_outcome_leader(
        coordination_token=setup.coordination_token,
        ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.GATE_ERROR_DISCARDED,
        error_hash="b" * 16,
    )

    summary = load_discard_summaries_from_db(setup.db, [setup.run_id])[setup.run_id]

    assert summary.total == 1
    assert summary.gate_errors == 1
    assert summary.sink_discards == 0
    assert [stage.model_dump() for stage in summary.stages] == [
        {
            "stage": "gate_evaluation",
            "node_id": "threshold",
            "count": 1,
        }
    ]


def a_token_discarded_by_a_gate_error(
    run_id: str, attempts: list[tuple[str, int, NodeAttempt, NodeStateStatus]], *, db: LandscapeDB | None = None
) -> RecorderSetup:
    """One token whose gate attempts are recorded in the given order: (gate, step, attempt, status)."""
    setup = make_recorder_with_run(run_id=run_id, source_node_id="source-0", db=db)
    for gate in dict.fromkeys(gate for gate, _step, _attempt, _status in attempts):
        register_test_node(setup.data_flow, setup.run_id, gate, node_type=NodeType.GATE, plugin_name="config_gate")
    _row, token = setup.data_flow.create_row_with_token(
        coordination_token=setup.coordination_token,
        source_node_id=setup.source_node_id,
        row_index=0,
        data={"amount": "250.00"},
        source_row_index=0,
        ingest_sequence=0,
    )
    member = setup.coordination_token.membership
    for gate, step, attempt, status in attempts:
        state = setup.execution.begin_node_state(token.token_id, gate, step, {"amount": "250.00"}, member_token=member, attempt=attempt)
        if status is NodeStateStatus.COMPLETED:
            setup.execution.complete_node_state(
                state.state_id, NodeStateStatus.COMPLETED, output_data={"amount": "250.00"}, duration_ms=1.0, member_token=member
            )
        else:
            setup.execution.complete_node_state(
                state.state_id,
                NodeStateStatus.FAILED,
                member_token=member,
                duration_ms=1.0,
                error=ExecutionError(exception="gate expression evaluation failed", exception_type="ExpressionEvaluationError"),
            )
    setup.data_flow.record_token_outcome_leader(
        coordination_token=setup.coordination_token,
        ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.GATE_ERROR_DISCARDED,
        error_hash="b" * 16,
    )
    return setup


_FAILED = NodeStateStatus.FAILED
_COMPLETED = NodeStateStatus.COMPLETED
# A claim that takes the row up again numbers its attempts above every recorded one.
_NEXT_CLAIM = NodeAttempt.begins_claim(1)


FAILED_AT_TWO_GATES = [
    pytest.param(
        [("first", 1, FIRST_NODE_ATTEMPT, _FAILED), ("first", 1, _NEXT_CLAIM, _COMPLETED), ("second", 2, _NEXT_CLAIM, _FAILED)],
        "second",
        id="an_earlier_gate_failed_once_and_passed_when_the_row_was_processed_again",
    ),
    pytest.param(
        [("first", 1, FIRST_NODE_ATTEMPT, _COMPLETED), ("second", 2, FIRST_NODE_ATTEMPT, _FAILED), ("first", 1, _NEXT_CLAIM, _FAILED)],
        "first",
        id="a_later_gate_failed_once_and_the_row_was_discarded_earlier_when_processed_again",
    ),
    pytest.param(
        [
            ("first", 1, FIRST_NODE_ATTEMPT, _FAILED),
            ("first", 1, NodeAttempt(number=1, claim_first=0), _FAILED),
            ("first", 1, NodeAttempt(number=2, claim_first=0), _COMPLETED),
            ("second", 2, FIRST_NODE_ATTEMPT, _FAILED),
        ],
        "second",
        id="an_earlier_gate_failed_twice_and_passed_the_third_time",
    ),
]
"""Gate attempts of one discarded token, in the order they were recorded, and the gate that discarded it."""


@pytest.mark.parametrize(("attempts", "discarded_at"), FAILED_AT_TWO_GATES)
def test_discard_summary_counts_a_row_once_at_the_gate_whose_error_discarded_it(
    attempts: list[tuple[str, int, NodeAttempt, NodeStateStatus]], discarded_at: str
) -> None:
    """A row that was processed again can hold failed attempts at two gates. It was discarded once, by the last of them."""
    setup = a_token_discarded_by_a_gate_error("gate-error-two-gates-run", attempts)

    summary = load_discard_summaries_from_db(setup.db, [setup.run_id])[setup.run_id]

    assert summary.gate_errors == 1
    assert summary.total == 1
    assert [stage.model_dump() for stage in summary.stages] == [{"stage": "gate_evaluation", "node_id": discarded_at, "count": 1}]


def test_discard_summary_carries_stage_attribution_for_validation_and_transform_discards() -> None:
    setup = make_recorder_with_run(run_id="discard-stage-run", source_node_id="source_csv")
    transform_id = register_test_node(
        setup.data_flow,
        setup.run_id,
        "normalize_url",
        node_type=NodeType.TRANSFORM,
        plugin_name="url_normalizer",
    )
    row, token = setup.data_flow.create_row_with_token(
        coordination_token=setup.coordination_token,
        source_node_id=setup.source_node_id,
        row_index=0,
        data={"url": ""},
        source_row_index=0,
        ingest_sequence=0,
    )
    now = datetime.now(tz=UTC)
    with setup.db.write_connection() as conn:
        conn.execute(
            validation_errors_table.insert(),
            [
                {
                    "error_id": "verr_discard_1",
                    "source_error_ordinal": landscape.recorded_error_ordinals()[0],
                    "run_id": setup.run_id,
                    "node_id": setup.source_node_id,
                    "row_id": row.row_id,
                    "row_hash": fake_sha256("hash-validation-1"),
                    "row_data_json": "{}",
                    "error": "url field required",
                    "schema_mode": "fixed",
                    "destination": "discard",
                    "created_at": now,
                },
                {
                    "error_id": "verr_discard_2",
                    "source_error_ordinal": landscape.recorded_error_ordinals()[1],
                    "run_id": setup.run_id,
                    "node_id": setup.source_node_id,
                    "row_id": row.row_id,
                    "row_hash": fake_sha256("hash-validation-2"),
                    "row_data_json": "{}",
                    "error": "url field required",
                    "schema_mode": "fixed",
                    "destination": "discard",
                    "created_at": now,
                },
            ],
        )
        conn.execute(
            transform_errors_table.insert().values(
                error_id="terr_discard_1",
                run_id=setup.run_id,
                token_id=token.token_id,
                transform_id=transform_id,
                row_hash=fake_sha256("hash-transform"),
                row_data_json="{}",
                error_details_json='{"reason":"validation_failed"}',
                destination="discard",
                created_at=now,
            )
        )
    # The transform stage counts tokens whose TERMINAL outcome is that discard.
    setup.data_flow.record_token_outcome_leader(
        coordination_token=setup.coordination_token,
        ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.QUARANTINED_AT_SOURCE,
        error_hash="a" * 16,
    )

    summary = load_discard_summaries_from_db(setup.db, [setup.run_id])[setup.run_id]

    assert summary.total == 3
    assert summary.validation_errors == 2
    assert summary.transform_errors == 1
    assert [stage.model_dump() for stage in summary.stages] == [
        {
            "stage": "source_validation",
            "node_id": "source_csv",
            "count": 2,
        },
        {
            "stage": "transform_validation",
            "node_id": "normalize_url",
            "count": 1,
            "reason": "validation_failed",
            "reason_text": "The row failed validation.",
            "rows": ({"row_id": row.row_id, "source_row_index": 0, "token_id": token.token_id},),
        },
    ]


def test_discard_summary_counts_each_token_once_when_a_resumed_attempt_rewrote_its_error() -> None:
    """Two attempts' transform_errors rows for N tokens count N, not 2N (elspeth-5887fb7928 E8).

    ``transform_errors`` has no ``(token_id, transform_id)`` uniqueness: an
    error write that committed before a crash is written again by the resumed
    attempt, through the same writer. Both rows stay as audit evidence; the
    discard summary counts discarded tokens.
    """
    setup = make_recorder_with_run(run_id="discard-two-attempts-run", source_node_id="source-0")
    transform_id = register_test_node(setup.data_flow, setup.run_id, "batch_sum", node_type=NodeType.TRANSFORM, plugin_name="batch_sum")
    member = leader_member_token(setup.factory, setup.run_id)
    expected_rows = []
    for index in range(3):
        row, token = setup.data_flow.create_row_with_token(
            coordination_token=setup.coordination_token,
            source_node_id=setup.source_node_id,
            row_index=index,
            data={"id": index},
            source_row_index=index,
            ingest_sequence=index,
        )
        expected_rows.append({"row_id": row.row_id, "source_row_index": index, "token_id": token.token_id})
        work_item = claim_test_work_item(setup.factory, member_token=member, token_id=token.token_id, node_id=transform_id)
        for _attempt in range(2):
            setup.data_flow.record_transform_error(
                ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
                transform_id=transform_id,
                row_data={"id": index},
                error_details={"reason": "validation_failed"},
                destination="discard",
                member_token=member,
                work_item=work_item,
            )
        setup.data_flow.record_token_outcome_leader(
            coordination_token=setup.coordination_token,
            ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="a" * 16,
        )
    with setup.db.connection() as conn:
        rows = conn.execute(select(transform_errors_table.c.error_id).where(transform_errors_table.c.run_id == setup.run_id)).all()
    assert len(rows) == 6, "control: both attempts' rows are in the audit trail"

    summary = load_discard_summaries_from_db(setup.db, [setup.run_id])[setup.run_id]

    assert summary.transform_errors == 3
    assert summary.total == 3
    assert [stage.model_dump() for stage in summary.stages] == [
        {
            "stage": "transform_validation",
            "node_id": transform_id,
            "count": 3,
            "reason": "validation_failed",
            "reason_text": "The row failed validation.",
            "rows": tuple(expected_rows),
        },
    ]


def test_sqlite_database_file_missing_handles_uri_urls() -> None:
    from elspeth.web.execution.discard_summary import _sqlite_database_file_missing

    # Non-existent files (plain and file:-URI SQLite forms)
    assert _sqlite_database_file_missing("sqlite:///nonexistent.db") is True
    assert _sqlite_database_file_missing("sqlite:///file:nonexistent.db?uri=true") is True
    assert _sqlite_database_file_missing("sqlite:///file:/nonexistent/abs/audit.db?uri=true") is True

    # Memory / non-sqlite should return False (not missing / ignored)
    assert _sqlite_database_file_missing("sqlite://") is False
    assert _sqlite_database_file_missing("sqlite:///:memory:") is False
    assert _sqlite_database_file_missing("postgresql://localhost/db") is False


def test_sqlite_database_file_missing_with_existing_files(tmp_path) -> None:
    from elspeth.web.execution.discard_summary import _sqlite_database_file_missing

    db_file = tmp_path / "audit.db"
    db_file.touch()

    # Normal SQLite path
    assert _sqlite_database_file_missing(f"sqlite:///{db_file}") is False

    # file:-URI SQLite paths (various formats) resolve to the same file
    assert _sqlite_database_file_missing(f"sqlite:///file:{db_file}?uri=true") is False
    assert _sqlite_database_file_missing(f"sqlite:///file:///{db_file}?uri=true") is False
