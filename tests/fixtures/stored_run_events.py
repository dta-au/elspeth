"""Writer payloads for run event storage tests."""

from elspeth.web.execution.schemas import (
    CompletedData,
    ProgressData,
    RunAccounting,
    RunAccountingIntegrity,
    RunAccountingRouting,
    RunAccountingSource,
    RunAccountingTokens,
)


def progress(rows: int) -> ProgressData:
    return ProgressData(
        source_rows_processed=rows,
        tokens_succeeded=rows,
        tokens_failed=0,
        tokens_quarantined=0,
        tokens_routed_success=0,
        tokens_routed_failure=0,
    )


def completion(rows: int = 2) -> CompletedData:
    return CompletedData(
        status="completed_with_failures",
        landscape_run_id="landscape",
        accounting=RunAccounting(
            source=RunAccountingSource(rows_read=rows, rows_processed=rows, rows_rejected=0),
            tokens=RunAccountingTokens(emitted=rows, terminal=rows, succeeded=rows, failed=0, structural=0, pending=0, abandoned=0),
            routing=RunAccountingRouting(routed_success=0, routed_failure=0, quarantined=0, discarded=0),
            sources_cut_short=["first", "second"],
            integrity=RunAccountingIntegrity(closure="closed", missing_terminal_outcomes=0, duplicate_terminal_outcomes=0),
        ),
    )
