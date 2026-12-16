"""Check that the protocol record validators follow their Literal owners."""

from dataclasses import replace
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.literal_values import literal_values
from elspeth.web.sessions import protocol


@pytest.fixture
def audit_access() -> protocol.AuditAccessLogRecord:
    return protocol.AuditAccessLogRecord(
        id="audit-access-1",
        timestamp=datetime(2026, 12, 6, tzinfo=UTC),
        session_id="session-1",
        requesting_principal="principal-1",
        request_path="/audit",
        query_args={},
        ip_address=None,
        writer_principal="admin_tool",
    )


@pytest.mark.parametrize("principal", literal_values(protocol.AuditAccessWriterPrincipal))
def test_live_writer_owner_member_is_admitted(audit_access: protocol.AuditAccessLogRecord, principal: str) -> None:
    assert replace(audit_access, writer_principal=principal).writer_principal == principal


def test_live_writer_owner_nonmember_is_refused(audit_access: protocol.AuditAccessLogRecord) -> None:
    with pytest.raises(AuditIntegrityError) as exc:
        replace(audit_access, writer_principal="test_added_writer")
    assert str(exc.value) == "audit_access_log.writer_principal is invalid"


def test_added_writer_owner_member_is_admitted(audit_access: protocol.AuditAccessLogRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    widened = Literal[protocol.AuditAccessWriterPrincipal, "test_added_writer"]
    values = frozenset(literal_values(widened))
    assert values - frozenset(literal_values(protocol.AuditAccessWriterPrincipal)) == {"test_added_writer"}
    # Permit the same test to run against the base, which has no derived constant.
    monkeypatch.setattr(protocol, "_AUDIT_ACCESS_WRITER_PRINCIPAL_VALUES", values, raising=False)

    try:
        record = replace(audit_access, writer_principal="test_added_writer")
    except AuditIntegrityError as exc:
        pytest.fail(f"Added writer owner member was refused: {exc}", pytrace=False)
    assert record.writer_principal == "test_added_writer"


def test_removed_writer_owner_member_is_refused(audit_access: protocol.AuditAccessLogRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    narrowed = Literal["audit_grade_view", "workflow_inspect"]
    values = frozenset(literal_values(narrowed))
    assert values == frozenset(literal_values(protocol.AuditAccessWriterPrincipal)) - {"admin_tool"}
    monkeypatch.setattr(protocol, "_AUDIT_ACCESS_WRITER_PRINCIPAL_VALUES", values, raising=False)

    with pytest.raises(AuditIntegrityError) as exc:
        replace(audit_access, writer_principal="admin_tool")
    assert str(exc.value) == "audit_access_log.writer_principal is invalid"
    assert replace(audit_access, writer_principal="workflow_inspect").writer_principal == "workflow_inspect"


@pytest.fixture
def completed_run() -> protocol.RunRecord:
    timestamp = datetime(2026, 12, 6, tzinfo=UTC)
    return protocol.RunRecord(
        id=uuid4(),
        session_id=uuid4(),
        state_id=uuid4(),
        status="completed",
        started_at=timestamp,
        finished_at=timestamp,
        rows_processed=1,
        rows_succeeded=1,
        rows_failed=0,
        rows_routed_success=0,
        rows_routed_failure=0,
        rows_quarantined=0,
        error=None,
        landscape_run_id="landscape-1",
        pipeline_yaml=None,
    )


@pytest.mark.parametrize("status", literal_values(protocol.OperatorCompletionSessionRunStatus))
def test_live_completion_owner_member_requires_landscape_id(completed_run: protocol.RunRecord, status: str) -> None:
    assert replace(completed_run, status=status).status == status
    counters = {"rows_processed": 0, "rows_succeeded": 0} if status == "empty" else {}
    with pytest.raises(AuditIntegrityError) as exc:
        replace(completed_run, status=status, landscape_run_id=None, **counters)
    assert str(exc.value) == f"Tier 1: status={status!r} run is missing landscape_run_id"


def test_live_completion_owner_nonmember_does_not_require_landscape_id(completed_run: protocol.RunRecord) -> None:
    assert replace(completed_run, status="cancelled", landscape_run_id=None).landscape_run_id is None


def test_added_completion_owner_member_requires_landscape_id(completed_run: protocol.RunRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    widened = Literal[protocol.OperatorCompletionSessionRunStatus, "cancelled"]
    values = frozenset(literal_values(widened))
    assert values - frozenset(literal_values(protocol.OperatorCompletionSessionRunStatus)) == {"cancelled"}
    monkeypatch.setattr(protocol, "OPERATOR_COMPLETION_RUN_STATUS_VALUES", values)

    assert replace(completed_run, status="cancelled").status == "cancelled"
    with pytest.raises(AuditIntegrityError) as exc:
        replace(completed_run, status="cancelled", landscape_run_id=None)
    assert str(exc.value) == "Tier 1: status='cancelled' run is missing landscape_run_id"


def test_removed_completion_owner_member_does_not_require_landscape_id(
    completed_run: protocol.RunRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    narrowed = Literal["completed_with_failures", "empty"]
    values = frozenset(literal_values(narrowed))
    assert values == frozenset(literal_values(protocol.OperatorCompletionSessionRunStatus)) - {"completed"}
    monkeypatch.setattr(protocol, "OPERATOR_COMPLETION_RUN_STATUS_VALUES", values)

    try:
        record = replace(completed_run, landscape_run_id=None)
    except AuditIntegrityError as exc:
        pytest.fail(f"Removed completion owner member still required a Landscape ID: {exc}", pytrace=False)
    assert record.status == "completed"
    assert record.landscape_run_id is None

    with pytest.raises(AuditIntegrityError) as exc:
        replace(completed_run, status="completed_with_failures", landscape_run_id=None)
    assert str(exc.value) == "Tier 1: status='completed_with_failures' run is missing landscape_run_id"
