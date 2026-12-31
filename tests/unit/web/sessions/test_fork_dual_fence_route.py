from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from structlog.stdlib import BoundLogger
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.coordination.contracts import (
    CloseReleaseOutcome,
    FenceLossReason,
    SessionOperationContext,
    SessionOperationFence,
    SessionOperationFenceLost,
    SessionOperationKind,
)
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.sessions.protocol import SessionOperationAuthority
from elspeth.web.sessions.routes import sessions


def test_fork_route_acquires_parent_with_receipt_and_uses_composite_everywhere() -> None:
    source = inspect.getsource(sessions.register_session_routes)
    reserve = source.index("reserved = await reserve_or_replay_operation_receipt")
    adopt = source.index("parent_lease = reserved.session_lease")
    assert reserve < adopt
    assert "session_operation_context=parent_operation_lease.context" in source
    assert "staged.authority," in source
    assert "fail_fork_operation_receipt" in source
    # Blob copy/cleanup carry an exact fork write fence while settlement and
    # failure consume the parent/child composite authority.
    assert "cleanup_blobs_for_fork(" in source
    assert "BlobForkWriteFence(" in source


def test_fork_route_reverse_close_preserves_primary_retry_or_cancellation() -> None:
    source = inspect.getsource(sessions.register_session_routes)
    close_helper = inspect.getsource(sessions._close_fork_operation_leases)
    assert "for lease in (child, parent)" in close_helper
    assert "if primary is not None:" in close_helper
    assert "primary.add_note" in close_helper
    assert "sys.exception()" in source
    assert "SessionOperationFenceLost," in source


def _failing_lease(label: str, calls: list[str], raise_error: Callable[[], None] | None = None) -> SessionOperationLease:
    context = SessionOperationContext(
        fence=SessionOperationFence(session_id=str(uuid4()), operation_id=str(uuid4()), lease_token="test-lease", operation_epoch=1),
        operation_kind=SessionOperationKind.SESSION_FORK,
    )
    authority = MagicMock(spec=SessionOperationAuthority)

    def fail_release(actual_context: SessionOperationContext) -> None:
        assert actual_context is context
        calls.append(label)
        if raise_error is None:
            raise SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
        raise_error()

    # The lease's close releases through release_at_close.
    authority.release_at_close.side_effect = fail_release
    return SessionOperationLease(authority, context, lease_seconds=30, renew_interval_seconds=10)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "primary",
    [
        SessionOperationFenceLost(FenceLossReason.STALE_EPOCH),
        pytest.param(asyncio.CancelledError(), id="cancelled"),
    ],
)
async def test_reverse_close_never_replaces_stale_retry_or_cancellation(
    primary: BaseException,
) -> None:
    calls: list[str] = []
    child = _failing_lease("child", calls)
    parent = _failing_lease("parent", calls)

    with capture_logs() as logs:
        await sessions._close_fork_operation_leases(child, parent, primary)

    assert calls == ["child", "parent"]
    assert child.closed and parent.closed
    assert len(primary.__notes__) == 2
    records = [record for record in logs if record["event"] == "session.fork_lease_cleanup_failed"]
    assert [(record["session_id"], record["operation_id"], record["exc_class"]) for record in records] == [
        (lease.context.fence.session_id, lease.context.fence.operation_id, "SessionOperationFenceLost") for lease in (child, parent)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("two_failures", [False, True])
async def test_reverse_close_propagates_integrity_after_closing_both_leases(two_failures: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    child_error = AuditIntegrityError("child release integrity")
    child_cause = ValueError("child's original cause")
    child_error.__cause__ = child_cause
    parent_error = AuditIntegrityError("parent release integrity") if two_failures else OSError("parent release")

    def fail_child_release() -> None:
        raise child_error

    def fail_parent_release() -> None:
        raise parent_error

    child = _failing_lease("child", calls, fail_child_release)
    parent = _failing_lease("parent", calls, fail_parent_release)
    cancellation = asyncio.CancelledError()
    logger_error = AuditIntegrityError("diagnostic integrity")
    diagnostic = MagicMock(spec=sessions._log_last_resort_diagnostic, side_effect=logger_error)
    monkeypatch.setattr(sessions, "_log_last_resort_diagnostic", diagnostic)

    with capture_logs() as logs, pytest.raises(AuditIntegrityError) as caught:
        await sessions._close_fork_operation_leases(child, parent, cancellation)

    assert calls == ["child", "parent"]
    assert child.closed and parent.closed
    diagnostic.assert_not_called()
    assert caught.value is child_error
    if two_failures:
        assert caught.value.__cause__ is child_cause
        assert caught.value.__notes__ == [f"HTTP exception group omitted {type(parent_error).__name__} under response precedence"]
        (record,) = [record for record in logs if record["event"] == "http_exception_group_reduced"]
        assert "AuditIntegrityError" in record["losers"]
        assert record["loser_count"] == 1
        assert record["tier1_loser_sites"] == (f"{__name__}:{fail_parent_release.__code__.co_firstlineno + 1}",)
    else:
        assert caught.value.__cause__ is cancellation


def _released_lease(label: str, calls: list[str]) -> SessionOperationLease:
    context = SessionOperationContext(
        fence=SessionOperationFence(session_id=str(uuid4()), operation_id=str(uuid4()), lease_token="test-lease", operation_epoch=1),
        operation_kind=SessionOperationKind.SESSION_FORK,
    )
    authority = MagicMock(spec=SessionOperationAuthority)

    def release(actual_context: SessionOperationContext) -> CloseReleaseOutcome:
        assert actual_context is context
        calls.append(label)
        return CloseReleaseOutcome.RELEASED_LIVE

    authority.release_at_close.side_effect = release
    return SessionOperationLease(authority, context, lease_seconds=30, renew_interval_seconds=10)


def _fail_closes(monkeypatch: pytest.MonkeyPatch, failures: list[tuple[SessionOperationLease, BaseException]]) -> None:
    original_close = SessionOperationLease.close

    async def close(lease: SessionOperationLease) -> None:
        await original_close(lease)
        for failing, error in failures:
            if failing is lease:
                raise error

    monkeypatch.setattr(SessionOperationLease, "close", close)


@pytest.mark.asyncio
async def test_reverse_close_cancellation_propagates_and_logs_both_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    child, parent = _released_lease("child", calls), _released_lease("parent", calls)
    cancellation = asyncio.CancelledError("child close cancelled")
    _fail_closes(monkeypatch, [(child, cancellation), (parent, OSError("parent release"))])
    primary = RuntimeError("fork failed")

    with capture_logs() as logs, pytest.raises(asyncio.CancelledError) as caught:
        await sessions._close_fork_operation_leases(child, parent, primary)

    assert caught.value is cancellation
    assert calls == ["child", "parent"]
    assert child.closed and parent.closed
    assert primary.__notes__ == ["Fork lease reverse-close also failed with OSError."]
    records = [record for record in logs if record["event"] == "session.fork_lease_cleanup_failed"]
    assert [(record["session_id"], record["exc_class"]) for record in records] == [
        (child.context.fence.session_id, "CancelledError"),
        (parent.context.fence.session_id, "OSError"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["two-cancellations", "integrity-close", "grouped-integrity-close", "integrity-primary", "grouped-integrity-primary"]
)
async def test_reverse_close_cancellation_escapes_alone_and_logs_every_other_failure(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    child, parent = _released_lease("child", calls), _released_lease("parent", calls)
    cancellation = asyncio.CancelledError("child close cancelled")
    primary: BaseException = RuntimeError("fork failed")
    grouped = ExceptionGroup("settlement failed", [RuntimeError("after commit"), ExceptionGroup("inner", [AuditIntegrityError("x")])])
    child_cancelled = (child, "CancelledError", [])
    pending: list[tuple[SessionOperationLease, str, list[str]]] = []
    if case == "two-cancellations":
        _fail_closes(monkeypatch, [(child, cancellation), (parent, asyncio.CancelledError("parent close cancelled"))])
        logged = [child_cancelled, (parent, "CancelledError", [])]
    elif case == "integrity-close":
        _fail_closes(monkeypatch, [(child, cancellation), (parent, AuditIntegrityError("parent release integrity"))])
        logged = [child_cancelled, (parent, "AuditIntegrityError", ["AuditIntegrityError"])]
    elif case == "grouped-integrity-close":
        _fail_closes(monkeypatch, [(child, cancellation), (parent, grouped)])
        logged = [child_cancelled, (parent, "ExceptionGroup", ["AuditIntegrityError"])]
    else:
        primary = AuditIntegrityError("settlement committed, then failed") if case == "integrity-primary" else grouped
        _fail_closes(monkeypatch, [(child, cancellation)])
        logged = [child_cancelled]
        pending = [(parent, type(primary).__name__, ["AuditIntegrityError"])]

    with capture_logs() as logs, pytest.raises(asyncio.CancelledError) as caught:
        await sessions._close_fork_operation_leases(child, parent, primary)

    assert caught.value is cancellation
    if case == "two-cancellations":
        assert caught.value.__notes__ == ["Fork lease close also raised CancelledError."]
    assert calls == ["child", "parent"]
    assert child.closed and parent.closed

    def emitted(event: str) -> list[tuple[str, str, str, list[str]]]:
        return [
            (record["session_id"], record["operation_id"], record["exc_class"], record["integrity_classes"])
            for record in logs
            if record["event"] == event
        ]

    def expected(rows: list[tuple[SessionOperationLease, str, list[str]]]) -> list[tuple[str, str, str, list[str]]]:
        return [(lease.context.fence.session_id, lease.context.fence.operation_id, exc_class, leaves) for lease, exc_class, leaves in rows]

    assert emitted("session.fork_lease_cleanup_failed") == expected(logged)
    assert emitted("session.fork_lease_cleanup_pending_integrity_failure") == expected(pending)
    assert all(record["log_level"] == "error" for record in logs)


@pytest.mark.asyncio
async def test_reverse_close_cancellation_wins_over_a_failing_integrity_diagnostic(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    child, parent = _released_lease("child", calls), _released_lease("parent", calls)
    cancellation = asyncio.CancelledError("child close cancelled")
    _fail_closes(monkeypatch, [(child, cancellation)])
    diagnostic = MagicMock(spec=sessions._log_last_resort_diagnostic, side_effect=AuditIntegrityError("diagnostic integrity"))
    monkeypatch.setattr(sessions, "_log_last_resort_diagnostic", diagnostic)

    with pytest.raises(asyncio.CancelledError) as caught:
        await sessions._close_fork_operation_leases(child, parent, None)

    assert caught.value is cancellation
    assert caught.value.__notes__ == ["Fork lease cleanup diagnostic also failed with AuditIntegrityError."]
    diagnostic.assert_called_once()
    assert parent.closed


@pytest.mark.asyncio
async def test_reverse_close_cancellation_wins_over_an_integrity_failure_in_the_real_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    child, parent = _released_lease("child", calls), _released_lease("parent", calls)
    cancellation = asyncio.CancelledError("child close cancelled")
    _fail_closes(monkeypatch, [(child, cancellation)])
    logger = MagicMock(spec=BoundLogger)
    logger.error.side_effect = AuditIntegrityError("log sink integrity")
    monkeypatch.setattr(sessions, "slog", logger)

    with pytest.raises(asyncio.CancelledError) as caught:
        await sessions._close_fork_operation_leases(child, parent, None)

    assert caught.value is cancellation
    assert caught.value.__notes__ == ["Fork lease cleanup diagnostic also failed with AuditIntegrityError."]
    logger.error.assert_called_once()
    assert parent.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_type", [SystemExit, KeyboardInterrupt])
@pytest.mark.parametrize("exit_closes_first", [True, False], ids=["exit-first", "cancellation-first"])
async def test_reverse_close_process_exit_outranks_a_cancellation(
    exit_type: type[BaseException], exit_closes_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    child, parent = _released_lease("child", calls), _released_lease("parent", calls)
    cancellation = asyncio.CancelledError("close cancelled")
    process_exit = exit_type("process exit")
    first, second = (process_exit, cancellation) if exit_closes_first else (cancellation, process_exit)
    _fail_closes(monkeypatch, [(child, first), (parent, second)])

    with capture_logs() as logs, pytest.raises(exit_type) as caught:
        await sessions._close_fork_operation_leases(child, parent, RuntimeError("fork failed"))

    assert caught.value is process_exit
    assert caught.value.__notes__ == ["Fork lease close also raised CancelledError."]
    assert calls == ["child", "parent"]
    assert child.closed and parent.closed
    assert [record["exc_class"] for record in logs if record["event"] == "session.fork_lease_cleanup_failed"] == [
        type(first).__name__,
        type(second).__name__,
    ]
