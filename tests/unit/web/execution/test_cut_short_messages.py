"""The stored error and a recovered run say which source was not read to its end."""

from unittest.mock import Mock
from uuid import UUID

import pytest

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.source_end import SourceCutShort
from elspeth.web.execution.recovery import RecoveryObservation, project_terminal
from elspeth.web.execution.service import _partial_completion_message, _structural_failure_message
from elspeth.web.sessions.protocol import RunRecord, SessionOperationMutationTransaction
from tests.unit.web.execution.test_run_accounting_schemas import _fanout_accounting

_CUT = SourceCutShort(source_name="primary", reason="the quoted field in the record that starts at line 12 is never closed")
_SENTENCE = (
    "Source 'primary' was not read to its end: the quoted field in the record that starts at line 12 is never closed. "
    "Reading stopped there; the rest was not read. "
)


def test_a_partial_run_names_the_source_before_the_counts() -> None:
    counts = {"rows_succeeded": 10, "rows_failed": 0, "rows_routed_failure": 0, "rows_quarantined": 0}

    message = _partial_completion_message(**counts, sources_cut_short=(_CUT,))

    assert message == _SENTENCE + _partial_completion_message(**counts)


def test_a_run_without_any_row_claims_no_failed_rows() -> None:
    message = _structural_failure_message(rows_processed=0, sources_cut_short=(_CUT,))

    assert message.startswith(_SENTENCE + "No row reached a success path (rows_processed=0")
    assert "All rows" not in message


def test_failed_rows_are_still_named_beside_the_source() -> None:
    message = _structural_failure_message(rows_processed=3, sources_cut_short=(_CUT,), failure_samples="- 3 rows")

    assert message == _SENTENCE + _structural_failure_message(rows_processed=3, failure_samples="- 3 rows")


@pytest.mark.parametrize(
    ("status", "stored", "error"),
    [
        (RunStatus.COMPLETED_WITH_FAILURES, "completed_with_failures", _CUT.sentence),
        (RunStatus.FAILED, "failed", f"Recovered authoritative failed Landscape run: {_CUT.sentence}"),
    ],
)
def test_a_recovered_run_stores_the_sentence(status: RunStatus, stored: str, error: str) -> None:
    run = Mock(spec=RunRecord)
    run.id = UUID("11111111-1111-1111-1111-111111111111")
    run.status = "running"
    run.landscape_run_id = str(run.id)
    transaction = Mock(spec=SessionOperationMutationTransaction)
    accounting = _fanout_accounting().model_copy(update={"sources_cut_short": [_CUT.sentence]})

    project_terminal(transaction, run=run, observation=RecoveryObservation(status, False, accounting))

    stored_run = transaction.runs.transition_run_status.call_args.kwargs
    assert (stored_run["status"], stored_run["error"]) == (stored, error)
    event = transaction.runs.append_terminal_run_event_once.call_args.kwargs["data"]
    assert (event["detail"] if stored == "failed" else event["accounting"]["sources_cut_short"][0]).endswith(_CUT.sentence)
