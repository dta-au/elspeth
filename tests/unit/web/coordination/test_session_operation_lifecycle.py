"""Async lifecycle proofs for renewable session-operation authority."""

from __future__ import annotations

import asyncio
import threading
import traceback
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError
from elspeth.web.coordination.contracts import (
    ArchiveDeleteReconciliation,
    CloseReleaseOutcome,
    FenceLossReason,
    SessionOperationContext,
    SessionOperationFence,
    SessionOperationFenceLost,
    SessionOperationKind,
    SessionOperationLeaseDisposition,
    SessionOperationTerminalOutcomeUnknown,
)
from elspeth.web.coordination.lifecycle import CLOSE_RELEASE_AFTER_RENEWAL_FAILURE, SessionOperationLease, leaves_the_lease_unproved
from elspeth.web.sessions.protocol import SessionOperationAuthority


class _FakeAuthority:
    """Thread-safe authority double with real blocking/cancellation seams."""

    def __init__(self) -> None:
        self.fence = SessionOperationFence(
            session_id=str(uuid4()),
            operation_id=str(uuid4()),
            lease_token="lease-token-for-tests",
            operation_epoch=7,
        )
        self.context = SessionOperationContext(
            fence=self.fence,
            operation_kind=SessionOperationKind.COMPOSE,
        )
        self.acquire_result: SessionOperationContext | None = None
        self.acquire_calls: list[dict[str, object]] = []
        self.compare_and_swap_calls: list[SessionOperationContext] = []
        self.renew_calls: list[tuple[SessionOperationContext, int]] = []
        self.release_attempts: list[SessionOperationContext] = []
        self.release_calls: list[SessionOperationContext] = []
        self.archive_delete_calls: list[SessionOperationContext] = []
        self.reconcile_archive_delete_calls: list[SessionOperationContext] = []
        self.events: list[str] = []
        self.lease_active = False
        self.acquire_started = threading.Event()
        self.acquire_allowed = threading.Event()
        self.acquire_allowed.set()
        self.compare_and_swap_started = threading.Event()
        self.compare_and_swap_allowed = threading.Event()
        self.compare_and_swap_allowed.set()
        self.compare_and_swap_finished = threading.Event()
        self.renew_called = threading.Event()
        self.release_called = threading.Event()
        self.release_allowed = threading.Event()
        self.release_allowed.set()
        self.release_finished = threading.Event()
        self.acquire_error: BaseException | None = None
        self.compare_and_swap_error: BaseException | None = None
        self.renew_error: BaseException | None = None
        self.release_error: BaseException | None = None
        self.archive_delete_error: BaseException | None = None
        self.archive_delete_started = threading.Event()
        self.archive_delete_allowed = threading.Event()
        self.archive_delete_allowed.set()
        self.reconcile_archive_delete_result = ArchiveDeleteReconciliation.CURRENT
        self.reconcile_archive_delete_error: BaseException | None = None
        self._lock = threading.Lock()

    def acquire(
        self,
        *,
        session_id: UUID,
        operation_kind: SessionOperationKind,
        owner_instance_id: str,
        lease_seconds: int,
    ) -> SessionOperationContext:
        self.acquire_started.set()
        self.acquire_allowed.wait(timeout=90)
        if self.acquire_error is not None:
            raise self.acquire_error
        with self._lock:
            self.acquire_calls.append(
                {
                    "session_id": session_id,
                    "operation_kind": operation_kind,
                    "owner_instance_id": owner_instance_id,
                    "lease_seconds": lease_seconds,
                }
            )
        with self._lock:
            self.lease_active = True
            if self.acquire_result is not None:
                return self.acquire_result
            self.context = SessionOperationContext(
                fence=self.fence,
                operation_kind=operation_kind,
            )
            return self.context

    def compare_and_swap(self, context: SessionOperationContext) -> None:
        with self._lock:
            self.compare_and_swap_calls.append(context)
            self.events.append("compare_and_swap")
        self.compare_and_swap_started.set()
        self.compare_and_swap_allowed.wait(timeout=90)
        try:
            if self.compare_and_swap_error is not None:
                raise self.compare_and_swap_error
        finally:
            self.compare_and_swap_finished.set()

    def renew(
        self,
        context: SessionOperationContext,
        *,
        lease_seconds: int,
    ) -> SessionOperationContext:
        with self._lock:
            self.renew_calls.append((context, lease_seconds))
            self.events.append("renew")
        self.renew_called.set()
        if self.renew_error is not None:
            raise self.renew_error
        return context

    def release(self, context: SessionOperationContext) -> None:
        with self._lock:
            self.release_attempts.append(context)
            self.events.append("release")
            if type(context) is not SessionOperationContext:
                self.release_called.set()
                raise TypeError("strict authority release requires an exact SessionOperationContext")
            self.release_calls.append(context)
        self.release_called.set()
        self.release_allowed.wait(timeout=90)
        try:
            if self.release_error is not None:
                raise self.release_error
            with self._lock:
                self.lease_active = False
        finally:
            self.release_finished.set()

    def release_at_close(self, context: SessionOperationContext) -> CloseReleaseOutcome:
        self.release(context)
        return CloseReleaseOutcome.RELEASED_LIVE

    def archive_delete(self, context: SessionOperationContext) -> None:
        with self._lock:
            self.archive_delete_calls.append(context)
            self.events.append("archive_delete")
        self.archive_delete_started.set()
        self.archive_delete_allowed.wait(timeout=90)
        if self.archive_delete_error is not None:
            raise self.archive_delete_error
        with self._lock:
            self.lease_active = False

    def reconcile_archive_delete(self, context: SessionOperationContext) -> ArchiveDeleteReconciliation:
        with self._lock:
            self.reconcile_archive_delete_calls.append(context)
            self.events.append("reconcile")
        if self.reconcile_archive_delete_error is not None:
            raise self.reconcile_archive_delete_error
        return self.reconcile_archive_delete_result


async def _wait_for_thread_event(event: threading.Event) -> None:
    async def wait() -> None:
        while not event.is_set():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(wait(), timeout=2)


def _lifecycle_traceback_local_text(error: BaseException) -> str:
    """Render only lifecycle-frame locals, including retained task state."""
    retained: list[str] = []
    for frame, _line_number in traceback.walk_tb(error.__traceback__):
        if not frame.f_code.co_filename.endswith("/elspeth/web/coordination/lifecycle.py"):
            continue
        for name, value in frame.f_locals.items():
            retained.append(f"{name}={value!r}")
            if isinstance(value, asyncio.Task):
                retained.append(f"task={value!r}")
    return "\n".join(retained)


async def _acquire(
    authority: _FakeAuthority,
    *,
    operation_kind: SessionOperationKind = SessionOperationKind.COMPOSE,
    renew_interval_seconds: float = 0.01,
) -> SessionOperationLease:
    return await SessionOperationLease.acquire(
        cast("SessionOperationAuthority", authority),
        session_id=UUID(authority.fence.session_id),
        operation_kind=operation_kind,
        owner_instance_id="instance-a",
        lease_seconds=30,
        renew_interval_seconds=renew_interval_seconds,
    )


@pytest.mark.asyncio
async def test_one_logical_operation_retains_one_immutable_fence_across_renewal() -> None:
    authority = _FakeAuthority()
    lease = await _acquire(authority, operation_kind=SessionOperationKind.BLOB_READ)
    initial_fence = lease.fence
    initial_context = lease.context

    await _wait_for_thread_event(authority.renew_called)
    lease.raise_if_lost()
    await lease.close()

    assert lease.context is initial_context
    assert initial_context.fence is initial_fence
    assert initial_context.operation_kind is SessionOperationKind.BLOB_READ
    assert lease.fence is initial_fence
    assert authority.acquire_calls == [
        {
            "session_id": UUID(authority.fence.session_id),
            "operation_kind": SessionOperationKind.BLOB_READ,
            "owner_instance_id": "instance-a",
            "lease_seconds": 30,
        }
    ]
    assert authority.renew_calls
    assert all(context is initial_context and seconds == 30 for context, seconds in authority.renew_calls)
    assert authority.release_calls == [initial_context]
    assert lease.closed is True


@pytest.mark.asyncio
async def test_renewal_waits_for_the_configured_cadence() -> None:
    authority = _FakeAuthority()
    lease = await _acquire(authority, renew_interval_seconds=0.05)

    await asyncio.sleep(0.005)
    assert authority.renew_calls == []
    await _wait_for_thread_event(authority.renew_called)
    await lease.close()


@pytest.mark.asyncio
async def test_renewal_fence_loss_is_recorded_surfaced_and_never_released() -> None:
    authority = _FakeAuthority()
    loss = SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
    authority.renew_error = loss
    lease = await _acquire(authority)

    observed = await lease.wait_until_lost()
    assert observed is loss
    with pytest.raises(SessionOperationFenceLost) as raised:
        lease.raise_if_lost()
    assert raised.value is loss
    with pytest.raises(SessionOperationFenceLost) as close_error:
        await lease.close()

    assert close_error.value is loss
    assert lease.renewal_error is loss
    assert authority.release_calls == []
    assert lease.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", CLOSE_RELEASE_AFTER_RENEWAL_FAILURE.error_types, ids=lambda error_type: error_type.__name__)
async def test_known_outcome_renewal_failure_is_surfaced_and_the_close_releases_its_own_fence(
    error_type: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = _FakeAuthority()
    # Built without its constructor so the case list is exactly the owned
    # constant: a type added to it is covered here with no second list.
    failure = error_type.__new__(error_type)
    if isinstance(failure, DBAPIError):
        failure.connection_invalidated = False
    authority.renew_error = failure
    # The lease has reached its end, so a renewal that got no answer is not tried again.
    monkeypatch.setattr(SessionOperationLease, "seconds_left", lambda _lease: 0.0)
    lease = await _acquire(authority)

    lost = await lease.wait_until_lost()
    if leaves_the_lease_unproved(failure):
        assert type(lost) is SessionOperationFenceLost and lost.reason is FenceLossReason.LEASE_EXPIRED
        assert lost.__cause__ is failure
    else:
        assert lost is failure
    with pytest.raises(type(lost)) as close_error:
        await lease.close()

    assert close_error.value is lost
    assert authority.release_calls == [authority.context]
    assert lease.disposition is SessionOperationLeaseDisposition.LOST


@pytest.mark.parametrize("reason", tuple(FenceLossReason), ids=lambda reason: reason.value)
def test_only_the_owned_fence_loss_reasons_leave_a_fence_to_release_at_close(reason: FenceLossReason) -> None:
    admitted = CLOSE_RELEASE_AFTER_RENEWAL_FAILURE.admits(SessionOperationFenceLost(reason), operation_kind=SessionOperationKind.COMPOSE)

    assert admitted is (reason in CLOSE_RELEASE_AFTER_RENEWAL_FAILURE.fence_loss_reasons)


@pytest.mark.parametrize("kind", tuple(SessionOperationKind), ids=lambda kind: kind.value)
def test_an_excluded_kind_never_releases_after_a_failed_renewal(kind: SessionOperationKind) -> None:
    """Every admitted renewal outcome is refused for an excluded kind, and only for it."""
    outcomes: list[BaseException] = [SessionOperationFenceLost(reason) for reason in CLOSE_RELEASE_AFTER_RENEWAL_FAILURE.fence_loss_reasons]
    outcomes.extend(error_type.__new__(error_type) for error_type in CLOSE_RELEASE_AFTER_RENEWAL_FAILURE.error_types)
    excluded = kind in CLOSE_RELEASE_AFTER_RENEWAL_FAILURE.excluded_operation_kinds

    assert CLOSE_RELEASE_AFTER_RENEWAL_FAILURE.admits(None, operation_kind=kind) is True
    for outcome in outcomes:
        assert CLOSE_RELEASE_AFTER_RENEWAL_FAILURE.admits(outcome, operation_kind=kind) is not excluded


@pytest.mark.asyncio
async def test_renewal_failure_of_unknown_kind_is_surfaced_without_a_release() -> None:
    authority = _FakeAuthority()
    failure = RuntimeError("renewal failed for an unclassified reason")
    assert not isinstance(failure, CLOSE_RELEASE_AFTER_RENEWAL_FAILURE.error_types)
    authority.renew_error = failure
    lease = await _acquire(authority)

    assert await lease.wait_until_lost() is failure
    with pytest.raises(RuntimeError) as close_error:
        await lease.close()

    assert close_error.value is failure
    assert authority.release_calls == []


@pytest.mark.asyncio
async def test_body_cancellation_still_joins_cleanup_and_releases_current_fence() -> None:
    authority = _FakeAuthority()

    async def cancelled_operation() -> None:
        async with await _acquire(authority, renew_interval_seconds=10):
            raise asyncio.CancelledError

    task = asyncio.create_task(cancelled_operation())
    with pytest.raises(asyncio.CancelledError):
        await task

    assert authority.release_calls == [authority.context]
    assert task.done()


@pytest.mark.asyncio
async def test_cancelled_acquire_releases_fence_minted_by_surviving_worker() -> None:
    authority = _FakeAuthority()
    authority.acquire_allowed.clear()
    acquire_task = asyncio.create_task(_acquire(authority))
    await _wait_for_thread_event(authority.acquire_started)

    acquire_task.cancel()
    authority.acquire_allowed.set()
    with pytest.raises(asyncio.CancelledError):
        await acquire_task
    await _wait_for_thread_event(authority.release_called)

    assert authority.release_calls == [authority.context]


@pytest.mark.asyncio
async def test_cancelled_adopt_joins_cas_and_releases_exact_context_before_first_cancellation_resumes() -> None:
    authority = _FakeAuthority()
    authority.compare_and_swap_allowed.clear()
    authority.release_allowed.clear()
    authority.lease_active = True
    context = authority.context
    adopt_task = asyncio.create_task(
        SessionOperationLease.adopt(
            cast("SessionOperationAuthority", authority),
            context,
            lease_seconds=30,
            renew_interval_seconds=10,
        )
    )
    await _wait_for_thread_event(authority.compare_and_swap_started)

    adopt_task.cancel("first-adoption-cancellation")
    await asyncio.sleep(0)
    cancellation_resumed_before_cas_finished = adopt_task.done()
    assert authority.release_calls == []

    authority.compare_and_swap_allowed.set()
    await _wait_for_thread_event(authority.compare_and_swap_finished)
    await _wait_for_thread_event(authority.release_called)
    assert adopt_task.done() is False
    adopt_task.cancel("second-adoption-cancellation")
    await asyncio.sleep(0)
    assert adopt_task.done() is False
    authority.release_allowed.set()
    await _wait_for_thread_event(authority.release_finished)
    with pytest.raises(asyncio.CancelledError) as raised:
        await adopt_task

    assert (
        cancellation_resumed_before_cas_finished,
        authority.release_calls,
    ) == (False, [context])
    assert raised.value.args == ("first-adoption-cancellation",)
    assert authority.compare_and_swap_calls == [context]
    assert authority.release_calls[0] is context
    assert authority.lease_active is False
    assert authority.renew_calls == []
    await asyncio.sleep(0)
    assert not any(task.get_name() == "session-operation-renewal" for task in asyncio.all_tasks() if task is not asyncio.current_task())


@pytest.mark.asyncio
async def test_cancelled_adopt_cas_and_release_failures_are_sanitized_and_cancellation_remains_primary() -> None:
    authority = _FakeAuthority()
    authority.compare_and_swap_allowed.clear()
    authority.lease_active = True
    context = authority.context
    cas_secret = "cas-secret-database-detail"
    release_secret = "release-secret-database-detail"  # secret-scan: allow-this-line
    authority.compare_and_swap_error = RuntimeError(cas_secret)
    authority.release_error = OSError(release_secret)
    adopt_task = asyncio.create_task(
        SessionOperationLease.adopt(
            cast("SessionOperationAuthority", authority),
            context,
            lease_seconds=30,
            renew_interval_seconds=10,
        )
    )
    await _wait_for_thread_event(authority.compare_and_swap_started)

    adopt_task.cancel("first-adoption-cancellation")
    asyncio.get_running_loop().call_soon(adopt_task.cancel, "second-adoption-cancellation")
    authority.compare_and_swap_allowed.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await adopt_task

    rendered = "".join(traceback.format_exception(raised.value))
    retained = _lifecycle_traceback_local_text(raised.value)
    notes = "\n".join(raised.value.__notes__)
    assert raised.value.args == ("first-adoption-cancellation",)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert cas_secret not in rendered
    assert release_secret not in rendered
    assert cas_secret not in retained
    assert release_secret not in retained
    assert "RuntimeError" in notes
    assert "OSError" in notes
    assert authority.compare_and_swap_calls == [context]
    assert authority.release_attempts == [context]
    assert authority.release_attempts[0] is context
    assert authority.renew_calls == []


@pytest.mark.asyncio
async def test_adopt_cas_failure_attempts_exact_release_and_preserves_sanitized_primary() -> None:
    authority = _FakeAuthority()
    authority.lease_active = True
    context = authority.context
    cas_error = RuntimeError("compare-and-swap acknowledgement failed")
    release_secret = "release-secret-database-detail"  # secret-scan: allow-this-line
    authority.compare_and_swap_error = cas_error
    authority.release_error = OSError(release_secret)

    with pytest.raises(RuntimeError) as raised:
        await SessionOperationLease.adopt(
            cast("SessionOperationAuthority", authority),
            context,
            lease_seconds=30,
            renew_interval_seconds=10,
        )

    rendered = "".join(traceback.format_exception(raised.value))
    retained = _lifecycle_traceback_local_text(raised.value)
    assert raised.value is cas_error
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert release_secret not in rendered
    assert release_secret not in retained
    assert "OSError" in "\n".join(raised.value.__notes__)
    assert authority.events == ["compare_and_swap", "release"]
    assert authority.release_attempts == [context]
    assert authority.release_attempts[0] is context
    assert authority.renew_calls == []


@pytest.mark.asyncio
async def test_adopt_cas_failure_cancellation_joins_blocked_release_and_sanitizes_cleanup_failures() -> None:
    authority = _FakeAuthority()
    authority.release_allowed.clear()
    authority.lease_active = True
    context = authority.context
    cas_secret = "compare-and-swap-secret-detail"  # secret-scan: allow-this-line
    release_secret = "release-secret-database-detail"  # secret-scan: allow-this-line
    authority.compare_and_swap_error = RuntimeError(cas_secret)
    authority.release_error = OSError(release_secret)
    adopt_task = asyncio.create_task(
        SessionOperationLease.adopt(
            cast("SessionOperationAuthority", authority),
            context,
            lease_seconds=30,
            renew_interval_seconds=10,
        )
    )
    await _wait_for_thread_event(authority.release_called)

    adopt_task.cancel("first-cleanup-cancellation")
    await asyncio.sleep(0)
    assert adopt_task.done() is False
    adopt_task.cancel("second-cleanup-cancellation")
    await asyncio.sleep(0)
    assert adopt_task.done() is False
    authority.release_allowed.set()
    await _wait_for_thread_event(authority.release_finished)
    with pytest.raises(asyncio.CancelledError) as raised:
        await adopt_task

    rendered = "".join(traceback.format_exception(raised.value))
    retained = _lifecycle_traceback_local_text(raised.value)
    notes = "\n".join(raised.value.__notes__)
    assert raised.value.args == ("first-cleanup-cancellation",)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert cas_secret not in rendered
    assert release_secret not in rendered
    assert cas_secret not in retained
    assert release_secret not in retained
    assert "RuntimeError" in notes
    assert "OSError" in notes
    assert authority.release_attempts == [context]
    assert authority.release_attempts[0] is context
    assert authority.renew_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lease_seconds", "renew_interval_seconds", "message", "release_fails"),
    [
        pytest.param(0, None, "lease_seconds", False, id="invalid-lease-seconds"),
        pytest.param(30, 30, "renew_interval_seconds", True, id="invalid-renew-interval"),
    ],
)
async def test_adopt_invalid_timing_releases_exact_context_before_preserving_validation_error(
    lease_seconds: int,
    renew_interval_seconds: float | None,
    message: str,
    release_fails: bool,
) -> None:
    authority = _FakeAuthority()
    authority.lease_active = True
    context = authority.context
    release_secret = "validation-release-secret-detail"  # secret-scan: allow-this-line
    if release_fails:
        authority.release_error = OSError(release_secret)

    with pytest.raises(ValueError, match=message) as raised:
        await SessionOperationLease.adopt(
            cast("SessionOperationAuthority", authority),
            context,
            lease_seconds=lease_seconds,
            renew_interval_seconds=renew_interval_seconds,
        )

    rendered = "".join(traceback.format_exception(raised.value))
    retained = _lifecycle_traceback_local_text(raised.value)
    notes = "\n".join(getattr(raised.value, "__notes__", ()))
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert release_secret not in rendered
    assert release_secret not in retained
    assert ("OSError" in notes) is release_fails
    assert authority.compare_and_swap_calls == []
    assert authority.release_attempts == [context]
    assert authority.release_attempts[0] is context
    assert authority.lease_active is release_fails
    assert authority.renew_calls == []


@pytest.mark.asyncio
async def test_adopt_invalid_timing_cancellation_joins_blocked_release_and_sanitizes_failures() -> None:
    authority = _FakeAuthority()
    authority.release_allowed.clear()
    authority.lease_active = True
    context = authority.context
    release_secret = "validation-release-secret-detail"  # secret-scan: allow-this-line
    validation_detail = "lease_seconds must be an exact integer from 1 through 3600"
    authority.release_error = OSError(release_secret)
    adopt_task = asyncio.create_task(
        SessionOperationLease.adopt(
            cast("SessionOperationAuthority", authority),
            context,
            lease_seconds=0,
        )
    )
    try:
        await _wait_for_thread_event(authority.release_called)
    except TimeoutError:
        with pytest.raises(ValueError, match="lease_seconds"):
            await adopt_task
        raise

    adopt_task.cancel("first-validation-cleanup-cancellation")
    await asyncio.sleep(0)
    assert adopt_task.done() is False
    adopt_task.cancel("second-validation-cleanup-cancellation")
    await asyncio.sleep(0)
    assert adopt_task.done() is False
    authority.release_allowed.set()
    await _wait_for_thread_event(authority.release_finished)
    with pytest.raises(asyncio.CancelledError) as raised:
        await adopt_task

    rendered = "".join(traceback.format_exception(raised.value))
    notes = "\n".join(raised.value.__notes__)
    assert raised.value.args == ("first-validation-cleanup-cancellation",)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert validation_detail not in rendered
    assert release_secret not in rendered
    assert "ValueError" in notes
    assert "OSError" in notes
    assert authority.compare_and_swap_calls == []
    assert authority.release_attempts == [context]
    assert authority.release_attempts[0] is context
    assert authority.renew_calls == []


@pytest.mark.asyncio
async def test_adopt_invalid_context_does_not_attempt_cleanup_without_safe_exact_capability() -> None:
    authority = _FakeAuthority()

    with pytest.raises(TypeError, match="exact SessionOperationContext"):
        await SessionOperationLease.adopt(
            cast("SessionOperationAuthority", authority),
            cast("SessionOperationContext", object()),
            lease_seconds=0,
        )

    assert authority.compare_and_swap_calls == []
    assert authority.release_attempts == []
    assert authority.renew_calls == []


@pytest.mark.asyncio
async def test_acquire_failure_does_not_start_renewal_or_attempt_release() -> None:
    authority = _FakeAuthority()
    failure = RuntimeError("claim rejected")
    authority.acquire_error = failure

    with pytest.raises(RuntimeError) as raised:
        await _acquire(authority)

    assert raised.value is failure
    assert authority.renew_calls == []
    assert authority.release_calls == []


@pytest.mark.asyncio
async def test_non_exact_acquired_context_is_released_before_validation_failure_surfaces() -> None:
    class DerivedContext(SessionOperationContext):
        pass

    authority = _FakeAuthority()
    returned_context = DerivedContext(
        fence=authority.fence,
        operation_kind=SessionOperationKind.COMPOSE,
    )
    authority.acquire_result = returned_context

    with pytest.raises(TypeError, match="exact SessionOperationContext"):
        await _acquire(authority)

    safe_context = SessionOperationContext(
        fence=returned_context.fence,
        operation_kind=returned_context.operation_kind,
    )
    assert len(authority.acquire_calls) == 1
    assert authority.release_attempts == [safe_context]
    assert authority.release_calls == [safe_context]
    assert type(authority.release_calls[0]) is SessionOperationContext
    assert authority.lease_active is False
    assert authority.renew_calls == []


@pytest.mark.asyncio
async def test_cancelled_acquire_releases_safe_exact_context_from_non_exact_worker_result() -> None:
    class DerivedContext(SessionOperationContext):
        pass

    authority = _FakeAuthority()
    returned_context = DerivedContext(
        fence=authority.fence,
        operation_kind=SessionOperationKind.COMPOSE,
    )
    authority.acquire_result = returned_context
    authority.acquire_allowed.clear()
    acquire_task = asyncio.create_task(_acquire(authority))
    await _wait_for_thread_event(authority.acquire_started)

    acquire_task.cancel()
    authority.acquire_allowed.set()
    with pytest.raises(asyncio.CancelledError):
        await acquire_task

    safe_context = SessionOperationContext(
        fence=returned_context.fence,
        operation_kind=returned_context.operation_kind,
    )
    assert authority.release_attempts == [safe_context]
    assert authority.release_calls == [safe_context]
    assert type(authority.release_calls[0]) is SessionOperationContext
    assert authority.lease_active is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("release_error", "expected_escape"),
    [
        pytest.param(None, "cancellation", id="release-succeeds"),
        pytest.param(
            OSError("invalid-context-release-secret-detail"), "cancellation", id="ordinary-release-failure"
        ),  # secret-scan: allow-this-line
        pytest.param(AuditIntegrityError("invalid-context release integrity failed"), "integrity", id="integrity-release-failure"),
    ],
)
async def test_cancelled_invalid_context_release_joins_blocked_release_and_preserves_failures(
    release_error: BaseException | None, expected_escape: str
) -> None:
    """Cancellation arriving while a rejected context is being released.

    This is the invalid-context branch of ``SessionOperationLease.acquire``:
    the authority already minted a context, validation rejected it, and the
    caller is cancelled while that context's release is still in the worker.
    The release must finish under repeated cancellation, an ordinary release
    failure and the validation failure survive only as class-name notes on the
    cancellation, and a Tier-1 release failure escapes as its own instance.
    """
    authority = _FakeAuthority()
    authority.release_allowed.clear()
    authority.release_error = release_error
    returned_context = SessionOperationContext(
        fence=authority.fence,
        operation_kind=SessionOperationKind.EXECUTE,
    )
    authority.acquire_result = returned_context
    acquire_task = asyncio.create_task(_acquire(authority, operation_kind=SessionOperationKind.COMPOSE))
    await _wait_for_thread_event(authority.release_called)

    acquire_task.cancel("first-invalid-context-cancellation")
    await asyncio.sleep(0)
    assert acquire_task.done() is False
    acquire_task.cancel("second-invalid-context-cancellation")
    await asyncio.sleep(0)
    assert acquire_task.done() is False
    authority.release_allowed.set()
    await _wait_for_thread_event(authority.release_finished)

    if expected_escape == "integrity":
        with pytest.raises(AuditIntegrityError) as integrity_raised:
            await acquire_task
        raised_value: BaseException = integrity_raised.value
        assert raised_value is release_error
        assert isinstance(raised_value.__cause__, asyncio.CancelledError)
        assert raised_value.__cause__.args == ("first-invalid-context-cancellation",)
    else:
        with pytest.raises(asyncio.CancelledError) as cancellation_raised:
            await acquire_task
        raised_value = cancellation_raised.value
        assert raised_value.args == ("first-invalid-context-cancellation",)

    rendered = "".join(traceback.format_exception(raised_value))
    retained = _lifecycle_traceback_local_text(raised_value)
    notes = "\n".join(raised_value.__notes__)
    assert "Session-operation context validation also failed with RuntimeError." in notes
    assert "different operation kind" not in rendered
    if release_error is None:
        assert "invalid-context release also failed" not in notes
    elif expected_escape == "cancellation":
        assert "Session-operation invalid-context release also failed with OSError." in notes
        assert "invalid-context-release-secret-detail" not in rendered
        assert "invalid-context-release-secret-detail" not in retained
    assert "release_error=" not in retained
    assert "release_task=" not in retained
    assert "acquire_tasks=[]" in retained
    assert "name='session-operation-acquire'" not in retained
    assert len(authority.acquire_calls) == 1
    assert authority.release_attempts == [returned_context]
    assert authority.release_calls == [returned_context]
    assert authority.renew_calls == []
    assert authority.lease_active is (release_error is not None)


@pytest.mark.asyncio
async def test_wrong_kind_acquired_context_is_released_before_protocol_failure_surfaces() -> None:
    authority = _FakeAuthority()
    returned_context = SessionOperationContext(
        fence=authority.fence,
        operation_kind=SessionOperationKind.EXECUTE,
    )
    authority.acquire_result = returned_context

    with pytest.raises(RuntimeError, match="operation kind"):
        await _acquire(authority, operation_kind=SessionOperationKind.COMPOSE)

    assert len(authority.acquire_calls) == 1
    assert authority.release_calls == [returned_context]
    assert type(authority.release_calls[0]) is SessionOperationContext
    assert authority.renew_calls == []


@pytest.mark.asyncio
async def test_invalid_context_release_failure_is_reduced_to_a_note_without_retaining_detail() -> None:
    authority = _FakeAuthority()
    authority.release_error = OSError("invalid-context-release-secret-detail")  # secret-scan: allow-this-line
    returned_context = SessionOperationContext(
        fence=authority.fence,
        operation_kind=SessionOperationKind.EXECUTE,
    )
    authority.acquire_result = returned_context

    with pytest.raises(RuntimeError, match="operation kind") as raised:
        await _acquire(authority, operation_kind=SessionOperationKind.COMPOSE)

    rendered = "".join(traceback.format_exception(raised.value))
    retained = _lifecycle_traceback_local_text(raised.value)
    assert "Session-operation invalid-context release also failed with OSError." in "\n".join(raised.value.__notes__)
    assert "invalid-context-release-secret-detail" not in rendered
    assert "invalid-context-release-secret-detail" not in retained
    assert "release_task=" not in retained
    assert "acquire_tasks=[]" in retained
    assert "name='session-operation-acquire'" not in retained
    assert authority.release_attempts == [returned_context]
    assert authority.release_calls == [returned_context]
    assert authority.lease_active is True
    assert authority.renew_calls == []


@pytest.mark.asyncio
async def test_non_exact_operation_kind_is_rejected_before_authority_acquisition() -> None:
    authority = _FakeAuthority()

    with pytest.raises(TypeError, match="exact SessionOperationKind"):
        await _acquire(
            authority,
            operation_kind=cast("SessionOperationKind", "compose"),
        )

    assert authority.acquire_calls == []
    assert authority.release_calls == []
    assert authority.renew_calls == []


@pytest.mark.asyncio
async def test_owned_task_is_joined_before_release() -> None:
    authority = _FakeAuthority()
    task_started = asyncio.Event()
    task_allowed = asyncio.Event()

    async def mutation_tail() -> None:
        task_started.set()
        await task_allowed.wait()

    lease = await _acquire(authority, renew_interval_seconds=10)
    owned = lease.create_task(mutation_tail(), name="test-session-mutation-tail")
    await task_started.wait()
    close_task = asyncio.create_task(lease.close())
    await asyncio.sleep(0)

    assert close_task.done() is False
    assert authority.release_calls == []
    task_allowed.set()
    await close_task

    assert owned.done()
    assert authority.release_calls == [authority.context]


@pytest.mark.asyncio
async def test_known_loss_cancels_owned_tasks_and_leaks_no_background_renewal() -> None:
    authority = _FakeAuthority()
    authority.renew_error = SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)
    owned_cancelled = asyncio.Event()

    async def child() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            owned_cancelled.set()

    lease = await _acquire(authority)
    owned = lease.create_task(child(), name="test-session-owned-child")
    await lease.wait_until_lost()
    with pytest.raises(SessionOperationFenceLost):
        await lease.close()
    renew_count_after_close = len(authority.renew_calls)
    await asyncio.sleep(0.03)

    assert owned.cancelled()
    assert owned_cancelled.is_set()
    assert len(authority.renew_calls) == renew_count_after_close
    # A passed deadline leaves the row with this lease's identity; the close
    # releases it after the owned task is cancelled and renewal has stopped.
    assert authority.release_calls == [authority.context]


@pytest.mark.asyncio
async def test_owned_task_exception_is_joined_then_propagated_after_release() -> None:
    authority = _FakeAuthority()
    failure = ValueError("mutation tail failed")

    async def failing_tail() -> None:
        raise failure

    lease = await _acquire(authority, renew_interval_seconds=10)
    lease.create_task(failing_tail(), name="test-session-failing-tail")

    with pytest.raises(ValueError) as raised:
        await lease.close()

    assert raised.value is failure
    assert authority.release_calls == [authority.context]
    assert lease.disposition is SessionOperationLeaseDisposition.RELEASED


@pytest.mark.asyncio
async def test_archive_consume_joins_children_stops_renewal_and_never_releases_after_confirmed_cascade() -> None:
    authority = _FakeAuthority()
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    child_allowed = asyncio.Event()

    async def child() -> None:
        authority.events.append("child_started")
        await child_allowed.wait()
        authority.events.append("child_done")

    owned = lease.create_task(child(), name="archive-owned-child")
    consume_task = asyncio.create_task(lease.consume_archive())
    await asyncio.sleep(0)
    assert authority.archive_delete_calls == []

    child_allowed.set()
    await consume_task

    assert owned.done()
    assert authority.archive_delete_calls == [lease.context]
    assert authority.reconcile_archive_delete_calls == []
    assert authority.release_calls == []
    assert authority.events[-2:] == ["child_done", "archive_delete"]
    assert lease.disposition is SessionOperationLeaseDisposition.CONSUMED
    assert lease.closed is True
    renew_count = len(authority.renew_calls)
    await asyncio.sleep(0.02)
    assert len(authority.renew_calls) == renew_count


@pytest.mark.asyncio
async def test_archive_consume_cancellation_after_confirmed_cascade_waits_and_never_releases() -> None:
    authority = _FakeAuthority()
    authority.archive_delete_allowed.clear()
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)

    consume_task = asyncio.create_task(lease.consume_archive())
    await _wait_for_thread_event(authority.archive_delete_started)
    consume_task.cancel()
    authority.archive_delete_allowed.set()

    with pytest.raises(asyncio.CancelledError):
        await consume_task

    assert authority.archive_delete_calls == [lease.context]
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.CONSUMED
    assert lease.closed is True


@pytest.mark.asyncio
async def test_archive_consume_cancelled_precommit_failure_reconciles_current_releases_then_raises_failure() -> None:
    authority = _FakeAuthority()
    authority.archive_delete_allowed.clear()
    authority.archive_delete_error = RuntimeError("precommit archive failure")
    authority.reconcile_archive_delete_result = ArchiveDeleteReconciliation.CURRENT
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)

    consume_task = asyncio.create_task(lease.consume_archive())
    await _wait_for_thread_event(authority.archive_delete_started)
    consume_task.cancel()
    authority.archive_delete_allowed.set()

    with pytest.raises(RuntimeError) as caught:
        await consume_task

    assert caught.value is authority.archive_delete_error
    assert isinstance(caught.value.__context__, asyncio.CancelledError)
    assert authority.reconcile_archive_delete_calls == [lease.context]
    assert authority.release_calls == [lease.context]
    assert lease.disposition is SessionOperationLeaseDisposition.RELEASED


@pytest.mark.asyncio
async def test_archive_consume_ambiguous_error_reconciles_consumed_without_release() -> None:
    authority = _FakeAuthority()
    authority.archive_delete_error = RuntimeError("connection dropped")
    authority.reconcile_archive_delete_result = ArchiveDeleteReconciliation.CONSUMED
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    callbacks: list[str] = []

    async def restore_current() -> None:
        callbacks.append("restore")

    async def finalize_consumed() -> None:
        callbacks.append("finalize")

    await lease.consume_archive(
        restore_current=restore_current,
        finalize_consumed=finalize_consumed,
    )

    assert authority.reconcile_archive_delete_calls == [lease.context]
    assert authority.release_calls == []
    assert callbacks == ["finalize"]
    assert lease.disposition is SessionOperationLeaseDisposition.CONSUMED


@pytest.mark.asyncio
async def test_archive_current_outcome_restores_before_release() -> None:
    authority = _FakeAuthority()
    primary = RuntimeError("archive action failed")
    authority.archive_delete_error = primary
    authority.reconcile_archive_delete_result = ArchiveDeleteReconciliation.CURRENT
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    restore_calls = 0
    finalize_calls = 0

    async def restore_current() -> None:
        nonlocal restore_calls
        restore_calls += 1
        assert authority.lease_active is True
        assert authority.release_calls == []
        authority.events.append("restore_current")

    async def finalize_consumed() -> None:
        nonlocal finalize_calls
        finalize_calls += 1

    with pytest.raises(RuntimeError) as raised:
        await lease.consume_archive(
            restore_current=restore_current,
            finalize_consumed=finalize_consumed,
        )

    assert raised.value is primary
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert restore_calls == 1
    assert finalize_calls == 0
    assert authority.events[-3:] == ["reconcile", "restore_current", "release"]
    assert authority.release_calls == [lease.context]
    assert lease.disposition is SessionOperationLeaseDisposition.RELEASED


@pytest.mark.asyncio
async def test_archive_restore_failure_never_releases_and_preserves_primary() -> None:
    authority = _FakeAuthority()
    primary_secret = "primary-operation-secret"
    restore_secret = "restore-filesystem-secret"
    primary = RuntimeError(primary_secret)
    authority.archive_delete_error = primary
    authority.reconcile_archive_delete_result = ArchiveDeleteReconciliation.CURRENT
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    restore_calls = 0

    async def restore_current() -> None:
        nonlocal restore_calls
        restore_calls += 1
        raise OSError(restore_secret)

    async def finalize_consumed() -> None:
        raise AssertionError("finalize must not run for CURRENT")

    with pytest.raises(RuntimeError) as raised:
        await lease.consume_archive(
            restore_current=restore_current,
            finalize_consumed=finalize_consumed,
        )

    rendered = "".join(traceback.format_exception(raised.value))
    assert raised.value is primary
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert restore_calls == 1
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.UNKNOWN
    assert "OSError" in "\n".join(raised.value.__notes__)
    assert restore_secret not in rendered


@pytest.mark.asyncio
async def test_archive_consumed_outcome_finalizes_once_and_never_releases() -> None:
    authority = _FakeAuthority()
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    finalize_started = asyncio.Event()
    finalize_allowed = asyncio.Event()
    finalize_calls = 0
    restore_calls = 0

    async def restore_current() -> None:
        nonlocal restore_calls
        restore_calls += 1

    async def finalize_consumed() -> None:
        nonlocal finalize_calls
        finalize_calls += 1
        finalize_started.set()
        await finalize_allowed.wait()

    consume_task = asyncio.create_task(
        lease.consume_archive(
            restore_current=restore_current,
            finalize_consumed=finalize_consumed,
        )
    )
    await finalize_started.wait()

    assert authority.release_calls == []
    assert consume_task.done() is False
    finalize_allowed.set()
    await consume_task

    assert finalize_calls == 1
    assert restore_calls == 0
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.CONSUMED


@pytest.mark.asyncio
async def test_archive_unknown_outcome_runs_no_compensation_callback() -> None:
    authority = _FakeAuthority()
    authority.archive_delete_error = RuntimeError("archive action failed")
    authority.reconcile_archive_delete_error = OSError("reconciliation unavailable")
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    callbacks: list[str] = []

    async def restore_current() -> None:
        callbacks.append("restore")

    async def finalize_consumed() -> None:
        callbacks.append("finalize")

    with pytest.raises(SessionOperationTerminalOutcomeUnknown):
        await lease.consume_archive(
            restore_current=restore_current,
            finalize_consumed=finalize_consumed,
        )

    assert callbacks == []
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.UNKNOWN


@pytest.mark.asyncio
async def test_archive_cancellation_joins_restore_before_release() -> None:
    authority = _FakeAuthority()
    authority.archive_delete_error = RuntimeError("archive action failed")
    authority.reconcile_archive_delete_result = ArchiveDeleteReconciliation.CURRENT
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    restore_started = asyncio.Event()
    restore_allowed = asyncio.Event()
    restore_calls = 0

    async def restore_current() -> None:
        nonlocal restore_calls
        restore_calls += 1
        restore_started.set()
        await restore_allowed.wait()

    async def finalize_consumed() -> None:
        raise AssertionError("finalize must not run for CURRENT")

    consume_task = asyncio.create_task(
        lease.consume_archive(
            restore_current=restore_current,
            finalize_consumed=finalize_consumed,
        )
    )
    await restore_started.wait()
    consume_task.cancel("first-cancellation")
    asyncio.get_running_loop().call_soon(consume_task.cancel, "second-cancellation")

    assert authority.release_calls == []
    restore_allowed.set()
    with pytest.raises(RuntimeError) as raised:
        await consume_task

    assert raised.value is authority.archive_delete_error
    assert isinstance(raised.value.__context__, asyncio.CancelledError)
    assert raised.value.__context__.args == ("first-cancellation",)
    assert restore_calls == 1
    assert authority.release_calls == [lease.context]
    assert lease.disposition is SessionOperationLeaseDisposition.RELEASED


@pytest.mark.asyncio
async def test_archive_cancellation_after_commit_joins_finalize() -> None:
    authority = _FakeAuthority()
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    finalize_started = asyncio.Event()
    finalize_allowed = asyncio.Event()
    finalize_calls = 0

    async def restore_current() -> None:
        raise AssertionError("restore must not run after commit")

    async def finalize_consumed() -> None:
        nonlocal finalize_calls
        finalize_calls += 1
        finalize_started.set()
        await finalize_allowed.wait()

    consume_task = asyncio.create_task(
        lease.consume_archive(
            restore_current=restore_current,
            finalize_consumed=finalize_consumed,
        )
    )
    await finalize_started.wait()
    consume_task.cancel("first-cancellation")
    asyncio.get_running_loop().call_soon(consume_task.cancel, "second-cancellation")

    assert consume_task.done() is False
    assert authority.release_calls == []
    finalize_allowed.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await consume_task

    assert raised.value.args == ("first-cancellation",)
    assert finalize_calls == 1
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.CONSUMED


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_type", [OSError, AuditIntegrityError])
async def test_archive_cleanup_failure_survives_cancellation(failure_type: type[Exception]) -> None:
    authority = _FakeAuthority()
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    finalize_started = asyncio.Event()
    finalize_allowed = asyncio.Event()
    cleanup_error = failure_type("finalization failed")

    async def restore_current() -> None:
        raise AssertionError("restore must not run after commit")

    async def finalize_consumed() -> None:
        finalize_started.set()
        await finalize_allowed.wait()
        raise cleanup_error

    consume_task = asyncio.create_task(
        lease.consume_archive(
            restore_current=restore_current,
            finalize_consumed=finalize_consumed,
        )
    )
    await finalize_started.wait()
    consume_task.cancel("first-cancellation")
    asyncio.get_running_loop().call_soon(consume_task.cancel, "second-cancellation")
    finalize_allowed.set()

    with pytest.raises(failure_type) as raised:
        await consume_task

    assert raised.value is cleanup_error
    assert isinstance(raised.value.__context__, asyncio.CancelledError)
    assert raised.value.__context__.args == ("first-cancellation",)
    assert consume_task.done()
    assert lease.closed
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.CONSUMED


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_type", [OSError, AuditIntegrityError])
async def test_close_release_failure_survives_repeated_cancellation(failure_type: type[Exception]) -> None:
    authority = _FakeAuthority()
    cleanup_error = failure_type("release failed")
    authority.release_error = cleanup_error
    authority.release_allowed.clear()
    lease = await _acquire(authority, renew_interval_seconds=10)
    close_task = asyncio.create_task(lease.close())
    await _wait_for_thread_event(authority.release_called)
    close_task.cancel("first-cancellation")
    await asyncio.sleep(0)
    close_task.cancel("second-cancellation")
    await asyncio.sleep(0)
    assert not close_task.done()
    authority.release_allowed.set()
    with pytest.raises(failure_type) as caught:
        await close_task
    assert caught.value is cleanup_error
    assert isinstance(caught.value.__context__, asyncio.CancelledError)
    assert caught.value.__context__.args == ("first-cancellation",)
    assert authority.release_finished.is_set()
    assert authority.release_attempts == [lease.context]
    assert lease.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("body_failure", [ValueError("body failed"), asyncio.CancelledError("cancelled body")])
async def test_context_exit_preserves_body_and_integrity_cleanup_failures(body_failure: BaseException) -> None:
    authority = _FakeAuthority()
    cleanup_error = AuditIntegrityError("release integrity failed")
    authority.release_error = cleanup_error
    lease = await _acquire(authority, renew_interval_seconds=10)
    with pytest.raises(BaseExceptionGroup) as caught:
        async with lease:
            raise body_failure
    assert caught.value.exceptions == (body_failure, cleanup_error)
    assert authority.release_finished.is_set()
    assert lease.closed


@pytest.mark.asyncio
async def test_context_exit_repeated_cancellation_preserves_original_body_cancellation() -> None:
    authority = _FakeAuthority()
    authority.release_allowed.clear()
    lease = await _acquire(authority, renew_interval_seconds=10)
    body_cancellation = asyncio.CancelledError("body-cancellation")

    async def run_body() -> None:
        async with lease:
            raise body_cancellation

    body_task = asyncio.create_task(run_body())
    await _wait_for_thread_event(authority.release_called)
    body_task.cancel("close-cancellation")
    authority.release_allowed.set()

    with pytest.raises(asyncio.CancelledError) as raised:
        await body_task

    assert raised.value is body_cancellation
    assert authority.release_finished.is_set()
    assert authority.release_attempts == [lease.context]
    assert lease.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cleanup_error",
    [OSError("release failed"), AuditIntegrityError("release integrity failed")],
    ids=["ordinary", "integrity"],
)
async def test_context_exit_repeated_cancellation_preserves_cleanup_failure(cleanup_error: BaseException) -> None:
    authority = _FakeAuthority()
    authority.release_allowed.clear()
    authority.release_error = cleanup_error
    lease = await _acquire(authority, renew_interval_seconds=10)
    body_cancellation = asyncio.CancelledError("body-cancellation")

    async def run_body() -> None:
        async with lease:
            raise body_cancellation

    body_task = asyncio.create_task(run_body())
    await _wait_for_thread_event(authority.release_called)
    body_task.cancel("close-cancellation")
    authority.release_allowed.set()

    with pytest.raises(BaseExceptionGroup) as raised:
        await body_task

    assert raised.value.exceptions == (body_cancellation, cleanup_error)
    assert authority.release_finished.is_set()
    assert authority.release_attempts == [lease.context]
    assert lease.closed


@pytest.mark.asyncio
async def test_archive_consume_unprovable_outcome_is_unknown_and_never_released() -> None:
    authority = _FakeAuthority()
    operation_id = "operation-secret-123"
    lease_token = "lease-secret-456"
    primary = RuntimeError(f"connection dropped operation_id={operation_id}")
    probe = OSError(f"database unavailable lease_token={lease_token}")
    authority.archive_delete_error = primary
    authority.reconcile_archive_delete_error = probe
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)

    with pytest.raises(SessionOperationTerminalOutcomeUnknown) as raised:
        await lease.consume_archive()

    rendered = "".join(traceback.format_exception(raised.value))
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert operation_id not in rendered
    assert lease_token not in rendered
    assert "RuntimeError" in "\n".join(raised.value.__notes__)
    assert "OSError" in "\n".join(raised.value.__notes__)
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.UNKNOWN


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_type", [AuditIntegrityError, OrchestrationInvariantError])
@pytest.mark.parametrize("finalization_fails", [False, True])
async def test_consumed_archive_retains_tier_one_failure_after_finalization(
    failure_type: type[Exception], finalization_fails: bool
) -> None:
    authority = _FakeAuthority()
    primary = failure_type("archive invariant failed")
    authority.archive_delete_error = primary
    authority.reconcile_archive_delete_result = ArchiveDeleteReconciliation.CONSUMED
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    callbacks: list[str] = []

    async def restore_current() -> None:
        callbacks.append("restore")

    async def finalize_consumed() -> None:
        callbacks.append("finalize")
        if finalization_fails:
            raise OSError("private-finalization-path")

    with pytest.raises(failure_type, match="archive invariant failed") as caught:
        await lease.consume_archive(restore_current=restore_current, finalize_consumed=finalize_consumed)

    assert caught.value is primary
    if finalization_fails:
        assert primary.__notes__ == ["Consumed archive finalization also failed with OSError."]
        assert "private-finalization-path" not in "".join(traceback.format_exception(primary))
    assert callbacks == ["finalize"]
    assert lease.disposition is SessionOperationLeaseDisposition.CONSUMED
    assert lease.closed
    assert authority.release_attempts == []


@pytest.mark.asyncio
async def test_archive_consume_reconciliation_fence_loss_is_lost_and_never_released() -> None:
    authority = _FakeAuthority()
    operation_id = "operation-secret-789"
    lease_token = "lease-secret-987"
    primary = RuntimeError(f"connection dropped operation_id={operation_id}")
    reconciliation_loss = SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
    reconciliation_loss.add_note(f"lease_token={lease_token}")
    authority.archive_delete_error = primary
    authority.reconcile_archive_delete_error = reconciliation_loss
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)

    with pytest.raises(SessionOperationFenceLost) as raised:
        await lease.consume_archive()

    rendered = "".join(traceback.format_exception(raised.value))
    assert raised.value is not reconciliation_loss
    assert raised.value.reason is FenceLossReason.STALE_EPOCH
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert operation_id not in rendered
    assert lease_token not in rendered
    assert "RuntimeError" in "\n".join(raised.value.__notes__)
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.LOST


@pytest.mark.asyncio
async def test_archive_consume_child_failure_releases_current_context_before_raising() -> None:
    authority = _FakeAuthority()
    child_error = ValueError("archive child failed")
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)

    async def failing_child() -> None:
        raise child_error

    lease.create_task(failing_child())
    with pytest.raises(ValueError) as raised:
        await lease.consume_archive()

    assert raised.value is child_error
    assert authority.archive_delete_calls == []
    assert authority.release_calls == [lease.context]
    assert lease.disposition is SessionOperationLeaseDisposition.RELEASED


@pytest.mark.asyncio
async def test_archive_consume_refuses_after_renewal_loss() -> None:
    authority = _FakeAuthority()
    loss = SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)
    authority.renew_error = loss
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE)
    await _wait_for_thread_event(authority.renew_called)
    assert await lease.wait_until_lost() is loss

    with pytest.raises(SessionOperationFenceLost) as raised:
        await lease.consume_archive()

    assert raised.value is loss
    assert authority.archive_delete_calls == []
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.LOST


@pytest.mark.asyncio
async def test_external_effect_guard_reproves_exact_authority_with_compare_and_swap() -> None:
    authority = _FakeAuthority()
    lease = await _acquire(authority, operation_kind=SessionOperationKind.EXECUTE, renew_interval_seconds=10)
    authority.compare_and_swap_calls.clear()

    lease.guard_external_effect()

    assert authority.compare_and_swap_calls == [lease.context]
    await lease.close()


@pytest.mark.asyncio
async def test_external_effect_guard_refuses_before_cas_after_renewal_loss() -> None:
    authority = _FakeAuthority()
    loss = SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)
    authority.renew_error = loss
    lease = await _acquire(authority, operation_kind=SessionOperationKind.EXECUTE)
    authority.compare_and_swap_calls.clear()
    await _wait_for_thread_event(authority.renew_called)
    assert await lease.wait_until_lost() is loss

    with pytest.raises(SessionOperationFenceLost) as raised:
        lease.guard_external_effect()

    assert raised.value is loss
    assert authority.compare_and_swap_calls == []
    with pytest.raises(SessionOperationFenceLost):
        await lease.close()


@pytest.mark.asyncio
async def test_archive_consume_is_idempotent_for_same_lease() -> None:
    authority = _FakeAuthority()
    authority.archive_delete_allowed.clear()
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)

    first = asyncio.create_task(lease.consume_archive())
    await _wait_for_thread_event(authority.archive_delete_started)
    second = asyncio.create_task(lease.consume_archive())
    authority.archive_delete_allowed.set()
    await asyncio.gather(first, second)
    await lease.close()

    assert authority.archive_delete_calls == [lease.context]
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.CONSUMED


@pytest.mark.asyncio
async def test_archive_consume_rejects_non_archive_and_after_normal_close_begins() -> None:
    ordinary = _FakeAuthority()
    ordinary_lease = await _acquire(ordinary, renew_interval_seconds=10)
    with pytest.raises(RuntimeError, match="ARCHIVE"):
        await ordinary_lease.consume_archive()
    await ordinary_lease.close()

    authority = _FakeAuthority()
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)
    child_allowed = asyncio.Event()
    lease.create_task(child_allowed.wait())
    close_task = asyncio.create_task(lease.close())
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="normal close"):
        await lease.consume_archive()
    child_allowed.set()
    await close_task
    assert lease.disposition is SessionOperationLeaseDisposition.RELEASED


def test_invalid_renew_interval_fails_before_authority_acquisition() -> None:
    authority = _FakeAuthority()

    async def acquire_with_interval(interval: float) -> None:
        await _acquire(authority, renew_interval_seconds=interval)

    for interval in (0.0, -1.0, 30.0, 31.0):
        with pytest.raises(ValueError, match="renew_interval_seconds"):
            asyncio.run(acquire_with_interval(interval))
    assert authority.acquire_calls == []


# ---------------------------------------------------------------------------
# Simultaneous-failure preservation (elspeth-ba3af151a7, elspeth-4844c270fa,
# elspeth-fa0e13545b): Tier-1 integrity failures survive as instances while
# ordinary secondary failures remain class-name notes.
# ---------------------------------------------------------------------------


def _members(error: BaseException) -> tuple[BaseException, ...]:
    assert isinstance(error, BaseExceptionGroup)
    return error.exceptions


@pytest.mark.asyncio
async def test_close_preserves_integrity_failure_from_second_child_behind_ordinary_release_failure() -> None:
    authority = _FakeAuthority()
    ordinary_child = ValueError("first child failed")
    integrity_child = AuditIntegrityError("second child integrity failed")
    release_error = OSError("release transport failed")
    authority.release_error = release_error
    lease = await _acquire(authority, renew_interval_seconds=10)

    async def fail_with(error: BaseException) -> None:
        raise error

    lease.create_task(fail_with(ordinary_child), name="ordinary-child")
    lease.create_task(fail_with(integrity_child), name="integrity-child")

    with pytest.raises(BaseExceptionGroup) as raised:
        await lease.close()

    assert _members(raised.value) == (release_error, integrity_child)
    assert "ValueError" in "\n".join(release_error.__notes__)
    assert authority.release_attempts == [lease.context]
    assert lease.closed


@pytest.mark.asyncio
async def test_close_preserves_integrity_child_failure_behind_renewal_loss() -> None:
    authority = _FakeAuthority()
    loss = SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
    authority.renew_error = loss
    integrity_child = AuditIntegrityError("child integrity failed during loss")
    child_started = asyncio.Event()

    async def child() -> None:
        child_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            raise integrity_child

    lease = await _acquire(authority)
    lease.create_task(child(), name="integrity-child")
    await child_started.wait()
    await lease.wait_until_lost()

    with pytest.raises(BaseExceptionGroup) as raised:
        await lease.close()

    assert _members(raised.value) == (loss, integrity_child)
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.LOST


@pytest.mark.asyncio
async def test_close_ordinary_secondary_failures_remain_notes_on_primary() -> None:
    authority = _FakeAuthority()
    child_error = ValueError("child failed")
    release_secret = "release-secret-database-detail"  # secret-scan: allow-this-line
    release_error = OSError(release_secret)
    authority.release_error = release_error
    lease = await _acquire(authority, renew_interval_seconds=10)

    async def failing_child() -> None:
        raise child_error

    lease.create_task(failing_child(), name="failing-child")
    with pytest.raises(OSError) as raised:
        await lease.close()

    assert raised.value is release_error
    assert "ValueError" in "\n".join(release_error.__notes__)


@pytest.mark.asyncio
@pytest.mark.parametrize("seam", ["acquire", "release"])
async def test_cancelled_acquire_integrity_failure_survives_cancellation(seam: str) -> None:
    authority = _FakeAuthority()
    authority.acquire_allowed.clear()
    integrity_error = AuditIntegrityError(f"{seam} integrity failed")
    if seam == "acquire":
        authority.acquire_error = integrity_error
    else:
        authority.release_error = integrity_error
    acquire_task = asyncio.create_task(_acquire(authority))
    await _wait_for_thread_event(authority.acquire_started)

    acquire_task.cancel("acquire-cancellation")
    authority.acquire_allowed.set()
    with pytest.raises(AuditIntegrityError) as raised:
        await acquire_task

    assert raised.value is integrity_error
    assert isinstance(raised.value.__context__, asyncio.CancelledError)
    assert raised.value.__context__.args == ("acquire-cancellation",)
    if seam == "release":
        assert authority.release_attempts == [authority.context]
    else:
        assert authority.release_attempts == []


@pytest.mark.asyncio
async def test_cancelled_acquire_ordinary_cleanup_failure_still_yields_cancellation() -> None:
    authority = _FakeAuthority()
    authority.acquire_allowed.clear()
    authority.release_error = OSError("release-secret-detail")  # secret-scan: allow-this-line
    acquire_task = asyncio.create_task(_acquire(authority))
    await _wait_for_thread_event(authority.acquire_started)

    acquire_task.cancel("acquire-cancellation")
    authority.acquire_allowed.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await acquire_task

    assert "OSError" in "\n".join(raised.value.__notes__)
    assert "release-secret-detail" not in "".join(traceback.format_exception(raised.value))
    retained = _lifecycle_traceback_local_text(raised.value)
    assert "release-secret-detail" not in retained
    assert "cleanup_task=" not in retained
    assert "acquire_tasks=[]" in retained
    assert "name='session-operation-acquire'" not in retained


@pytest.mark.asyncio
async def test_cancelled_acquire_ordinary_acquire_failure_is_reduced_to_a_note_without_retaining_detail() -> None:
    authority = _FakeAuthority()
    authority.acquire_allowed.clear()
    authority.acquire_error = OSError("acquire-secret-detail")  # secret-scan: allow-this-line
    acquire_task = asyncio.create_task(_acquire(authority))
    await _wait_for_thread_event(authority.acquire_started)

    acquire_task.cancel("acquire-cancellation")
    authority.acquire_allowed.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await acquire_task

    rendered = "".join(traceback.format_exception(raised.value))
    retained = _lifecycle_traceback_local_text(raised.value)
    assert raised.value.args == ("acquire-cancellation",)
    assert "Session-operation acquire cancellation cleanup also failed with OSError." in "\n".join(raised.value.__notes__)
    assert "acquire-secret-detail" not in rendered
    assert "acquire-secret-detail" not in retained
    assert "acquire_tasks=[]" in retained
    assert "name='session-operation-acquire'" not in retained
    assert "cleanup_task=" not in retained
    assert authority.release_attempts == []
    assert authority.renew_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cas_error", "release_error", "expected_members"),
    [
        pytest.param(
            AuditIntegrityError("cas integrity"), OSError("release-secret"), ("cas",), id="cas-integrity"
        ),  # secret-scan: allow-this-line
        pytest.param(
            RuntimeError("cas-secret"), AuditIntegrityError("release integrity"), ("release",), id="release-integrity"
        ),  # secret-scan: allow-this-line
        pytest.param(AuditIntegrityError("cas integrity"), AuditIntegrityError("release integrity"), ("cas", "release"), id="both"),
    ],
)
async def test_cancelled_adopt_integrity_failures_survive_cancellation(
    cas_error: BaseException, release_error: BaseException, expected_members: tuple[str, ...]
) -> None:
    authority = _FakeAuthority()
    authority.compare_and_swap_allowed.clear()
    authority.lease_active = True
    context = authority.context
    authority.compare_and_swap_error = cas_error
    authority.release_error = release_error
    adopt_task = asyncio.create_task(
        SessionOperationLease.adopt(
            cast("SessionOperationAuthority", authority),
            context,
            lease_seconds=30,
            renew_interval_seconds=10,
        )
    )
    await _wait_for_thread_event(authority.compare_and_swap_started)

    adopt_task.cancel("first-adoption-cancellation")
    authority.compare_and_swap_allowed.set()
    with pytest.raises(BaseException) as raised:
        await adopt_task

    by_name = {"cas": cas_error, "release": release_error}
    expected = tuple(by_name[name] for name in expected_members)
    if len(expected) == 1:
        assert raised.value is expected[0]
        assert isinstance(raised.value.__context__, asyncio.CancelledError)
        ordinary = release_error if expected_members == ("cas",) else cas_error
        assert type(ordinary).__name__ in "\n".join(raised.value.__notes__)
        assert str(ordinary) not in "".join(traceback.format_exception(raised.value))
    else:
        assert _members(raised.value) == expected
        assert isinstance(raised.value.__context__, asyncio.CancelledError)
    assert authority.release_attempts == [context]


@pytest.mark.asyncio
async def test_adopt_cas_failure_release_integrity_failure_is_preserved_with_primary() -> None:
    authority = _FakeAuthority()
    authority.lease_active = True
    context = authority.context
    cas_error = RuntimeError("compare-and-swap acknowledgement failed")
    release_error = AuditIntegrityError("release integrity failed")
    authority.compare_and_swap_error = cas_error
    authority.release_error = release_error

    with pytest.raises(BaseExceptionGroup) as raised:
        await SessionOperationLease.adopt(
            cast("SessionOperationAuthority", authority),
            context,
            lease_seconds=30,
            renew_interval_seconds=10,
        )

    assert _members(raised.value) == (cas_error, release_error)
    assert authority.release_attempts == [context]


@pytest.mark.asyncio
async def test_archive_restore_integrity_failure_is_preserved_with_primary() -> None:
    authority = _FakeAuthority()
    primary = RuntimeError("primary-operation-secret")
    restore_error = AuditIntegrityError("restore integrity failed")
    authority.archive_delete_error = primary
    authority.reconcile_archive_delete_result = ArchiveDeleteReconciliation.CURRENT
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)

    async def restore_current() -> None:
        raise restore_error

    async def finalize_consumed() -> None:
        raise AssertionError("finalize must not run for CURRENT")

    with pytest.raises(BaseExceptionGroup) as raised:
        await lease.consume_archive(restore_current=restore_current, finalize_consumed=finalize_consumed)

    assert _members(raised.value) == (primary, restore_error)
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.UNKNOWN
    assert lease.closed


@pytest.mark.asyncio
async def test_archive_reconciliation_integrity_failure_survives_unknown_terminal_classification() -> None:
    authority = _FakeAuthority()
    primary = RuntimeError("connection dropped operation_id=operation-secret-1")
    reconciliation_error = AuditIntegrityError("reconciliation integrity failed")
    authority.archive_delete_error = primary
    authority.reconcile_archive_delete_error = reconciliation_error
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)

    with pytest.raises(BaseExceptionGroup) as raised:
        await lease.consume_archive()

    terminal, preserved = _members(raised.value)
    assert isinstance(terminal, SessionOperationTerminalOutcomeUnknown)
    assert preserved is reconciliation_error
    assert "operation-secret-1" not in "".join(traceback.format_exception(terminal))
    assert authority.release_calls == []
    assert lease.disposition is SessionOperationLeaseDisposition.UNKNOWN


@pytest.mark.asyncio
async def test_archive_integrity_primary_survives_reconciliation_fence_loss() -> None:
    authority = _FakeAuthority()
    primary = AuditIntegrityError("archive invariant failed")
    authority.archive_delete_error = primary
    authority.reconcile_archive_delete_error = SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)

    with pytest.raises(BaseExceptionGroup) as raised:
        await lease.consume_archive()

    fence_loss, preserved = _members(raised.value)
    assert isinstance(fence_loss, SessionOperationFenceLost)
    assert fence_loss.reason is FenceLossReason.STALE_EPOCH
    assert preserved is primary
    assert lease.disposition is SessionOperationLeaseDisposition.LOST
    assert authority.release_calls == []


@pytest.mark.asyncio
async def test_archive_child_integrity_failure_survives_release_failure() -> None:
    authority = _FakeAuthority()
    child_error = AuditIntegrityError("archive child integrity failed")
    release_error = OSError("release failed")
    authority.release_error = release_error
    lease = await _acquire(authority, operation_kind=SessionOperationKind.ARCHIVE, renew_interval_seconds=10)

    async def failing_child() -> None:
        raise child_error

    lease.create_task(failing_child())
    with pytest.raises(BaseExceptionGroup) as raised:
        await lease.consume_archive()

    assert _members(raised.value) == (release_error, child_error)
    assert authority.archive_delete_calls == []
    assert lease.closed
