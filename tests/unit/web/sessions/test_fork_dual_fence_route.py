from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.coordination.contracts import (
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
