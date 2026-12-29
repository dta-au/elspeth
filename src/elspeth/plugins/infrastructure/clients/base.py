"""Base class for audited clients."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.call_data import LLMCallError
from elspeth.contracts.call_dispatch import InvalidCallRequest, PendingCall
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import FrameworkBugError, LimiterWaitInterrupted
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.limiter_wait import limiter_cancellations, measuring_limiter_wait
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage
from elspeth.core.rate_limit.registry import NoOpLimiter, combine_shutdown_events

if TYPE_CHECKING:
    from elspeth.contracts import Call
    from elspeth.contracts.audit_protocols import CallRecorder
    from elspeth.contracts.call_data import CallPayload
    from elspeth.contracts.contexts import LimiterProtocol
    from elspeth.contracts.events import TelemetryEvent

# Type alias for telemetry emit callback.
# When telemetry is disabled, orchestrator provides a no-op function.
# Clients always call this - never check for None.
TelemetryEmitCallback = Callable[["TelemetryEvent"], None]


@dataclass(slots=True)
class CallTiming:
    """One invocation's measurements, available even when dispatch raises."""

    latency_ms: float | None = None
    limiter_wait_ms: float | None = None

    @contextmanager
    def provider_call(self, *, parent: CallTiming | None = None) -> Iterator[None]:
        started = time.perf_counter()
        dispatched = True
        try:
            yield
        except InvalidHTTPHeaderValue:
            # The transport checked the final headers before dispatch.
            dispatched = False
            self.latency_ms = None
            raise
        finally:
            if dispatched:
                self.latency_ms = (time.perf_counter() - started) * 1000
                # A redirect parent covers all sends. Each hop owns its own wait.
                if parent is not None and parent.latency_ms is not None:
                    parent.latency_ms += self.latency_ms


def acquire_rate_limit(
    limiter: LimiterProtocol | None,
    shutdown_event: threading.Event | None = None,
    *,
    timing: CallTiming,
) -> None:
    """Measure acquisition and distinguish its cancellation from an interrupted send."""
    if limiter is None or isinstance(limiter, NoOpLimiter):
        return
    for cancellation in limiter_cancellations():
        shutdown_event = combine_shutdown_events(shutdown_event, cancellation)
    with measuring_limiter_wait():
        started = time.perf_counter()
        try:
            if shutdown_event is None:
                limiter.acquire()
            else:
                limiter.acquire(shutdown_event=shutdown_event)
        except InterruptedError as exc:
            raise LimiterWaitInterrupted() from exc
        finally:
            timing.limiter_wait_ms = (time.perf_counter() - started) * 1000


class AuditedClientBase:
    """Base class for clients that automatically record to audit trail.

    Provides common infrastructure for tracking external calls:
    - Reference to ExecutionRepository for audit storage and call index allocation
    - State ID or operation ID linking calls to their audit parent
    - Run ID and telemetry callback for operational visibility
    - Optional rate limiter for throttling external calls

    Subclasses implement specific client protocols (LLM, HTTP, etc.)
    while inheriting automatic audit recording, telemetry emission, and rate limiting.

    Thread Safety:
        The _next_call_index method delegates to ExecutionRepository.allocate_call_index(),
        which is thread-safe. Multiple threads and multiple client types can safely
        call this method concurrently without risk of call_index collisions.

    Call Index Coordination:
        Call indices are allocated centrally by the ExecutionRepository, ensuring
        UNIQUE(parent_id, call_index) across all client types (HTTP, LLM) and retry
        attempts. This prevents IntegrityError when multiple clients share the same
        state_id or operation_id.

    Telemetry:
        Clients emit ExternalCallCompleted events after successful Landscape recording.
        The telemetry_emit callback is always present - when telemetry is disabled,
        orchestrator provides a no-op. Clients never check for None.

    Rate Limiting:
        Clients optionally accept a rate limiter. When provided, _acquire_rate_limit()
        blocks until the rate limit allows the request. When None, no throttling occurs.
        Subclasses should call _acquire_rate_limit() before making external calls.
    """

    def __init__(
        self,
        execution: CallRecorder,
        state_id: str | None,
        run_id: str,
        telemetry_emit: TelemetryEmitCallback,
        *,
        operation_id: str | None = None,
        limiter: LimiterProtocol | None = None,
        token_id: str | None = None,
        coordination_token: CoordinationToken | None = None,
        member_token: WorkerMembershipToken | None = None,
        work_item: TokenWorkItem | None = None,
        llm_call_governance: LLMCallGovernance | None = None,
    ) -> None:
        """Initialize audited client.

        Args:
            execution: CallRecorder for audit trail storage and call index allocation
            state_id: Node state ID to associate calls with, if this client is
                bound to row processing
            run_id: Pipeline run ID for telemetry correlation
            telemetry_emit: Callback to emit telemetry events (no-op when disabled)
            operation_id: Operation ID to associate calls with, if this client
                is bound to run/node-level work such as runtime preflight
            limiter: Optional rate limiter for throttling requests (from RateLimitRegistry)
            token_id: Optional token identity for transform-context correlation
        """
        if (state_id is None) == (operation_id is None):
            raise FrameworkBugError("AuditedClientBase requires exactly one of state_id or operation_id")
        self._execution = execution
        self._state_id = state_id
        self._operation_id = operation_id
        self._run_id = run_id
        self._telemetry_emit = telemetry_emit
        self._limiter = limiter
        self._token_id = token_id
        self._coordination_token = coordination_token
        self._member_token = member_token
        self._work_item = work_item
        self._llm_call_governance = llm_call_governance

    def _before_llm_call(self) -> str | None:
        """Check host admission immediately before a chargeable dispatch."""
        if self._llm_call_governance is not None:
            return self._llm_call_governance.before_call()
        return None

    def _require_coordination_token(self) -> CoordinationToken:
        if not isinstance(self._coordination_token, CoordinationToken):
            raise FrameworkBugError("Operation audit requires the executor's leader token")
        return self._coordination_token

    def _require_member_token(self) -> WorkerMembershipToken:
        if not isinstance(self._member_token, WorkerMembershipToken):
            raise FrameworkBugError("Row audit requires the executor's member token")
        return self._member_token

    def _require_work_item(self) -> TokenWorkItem:
        if not isinstance(self._work_item, TokenWorkItem):
            raise FrameworkBugError("Row audit requires the executor's claimed work item")
        return self._work_item

    def _telemetry_token_id(self) -> str | None:
        """Get token_id for telemetry correlation when available."""
        return self._token_id

    def _telemetry_state_id(self) -> str | None:
        """Get state_id for telemetry parentage when this is a state call."""
        return self._state_id

    def _telemetry_operation_id(self) -> str | None:
        """Get operation_id for telemetry parentage when this is an operation call."""
        return self._operation_id

    def _next_call_index(self) -> int:
        """Get next call index for this audit parent (thread-safe).

        Delegates to ExecutionRepository for centralized call index allocation.
        This ensures unique indices across all client types sharing the same parent.

        Returns:
            Sequential call index, unique within this state_id or operation_id
            (not just this client)
        """
        if self._operation_id is not None:
            return self._execution.allocate_operation_call_index(self._operation_id, coordination_token=self._require_coordination_token())
        if self._state_id is None:
            raise FrameworkBugError("Audited client has neither state_id nor operation_id")
        return self._execution.allocate_call_index(
            self._state_id, member_token=self._require_member_token(), work_item=self._require_work_item()
        )

    def _begin_call(
        self,
        *,
        call_index: int,
        call_type: CallType,
        request_data: CallPayload,
        effect_class: CallEffect,
        approved_prompt_artifact_hash: str | None = None,
        llm_call_attempt: str | None = None,
    ) -> PendingCall:
        """Publish a single admitted request under this client's audit parent."""
        governance = self._llm_call_governance if call_type is CallType.LLM else None
        try:
            return self._execution.begin_call(
                state_id=self._state_id,
                member_token=self._member_token,
                work_item=self._work_item,
                operation_id=self._operation_id,
                coordination_token=self._coordination_token,
                call_index=call_index,
                call_type=call_type,
                effect_class=effect_class,
                request_data=request_data,
                approved_prompt_artifact_hash=approved_prompt_artifact_hash,
                call_id=llm_call_attempt,
            )
        except InvalidCallRequest as exc:
            if governance is not None and llm_call_attempt is not None:
                governance.after_call(llm_call_attempt, exc.call_id)
            raise

    def _record_call(
        self,
        *,
        call_index: int,
        call_type: CallType,
        status: CallStatus,
        request_data: CallPayload,
        response_data: CallPayload | None = None,
        error: CallPayload | None = None,
        latency_ms: float | None = None,
        limiter_wait_ms: float | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        llm_call_attempt: str | None = None,
        source_call_id: str | None = None,
        pending: PendingCall | None = None,
        effect_class: CallEffect | None = None,
    ) -> Call:
        """Record a call under the configured audit parent.

        ``approved_prompt_artifact_hash`` is the Phase 5b Task 9 cross-DB
        anchor: when an LLM transform is downstream of a resolved
        interpretation event, the runtime reads the SHA-256 from
        ``options.approved_prompt_artifact_hash`` on the node config and
        forwards it here. ``None`` for non-LLM calls and for LLM transforms
        that never went through an interpretation surface.
        """
        governance = self._llm_call_governance if call_type is CallType.LLM and source_call_id is None else None
        if governance is not None and llm_call_attempt is None:
            # SDK clients check headers and acquire before admission. The
            # header check may precede the first wait. HTTP-backed providers have
            # already admitted and must settle even a local refusal.
            if not (
                status is CallStatus.ERROR
                and isinstance(error, LLMCallError)
                and error.request_sent is False
                and latency_ms is None
                and (limiter_wait_ms is not None or error.type == InvalidHTTPHeaderValue.__name__)
                and response_data is None
                and token_usage == UNKNOWN_TOKEN_USAGE
            ):
                raise FrameworkBugError("Governed LLM audit outcome has no admitted attempt")
            governance = None
        if pending is not None:
            call = pending.settle(
                settled_at=governance.timestamp_for_outcome(llm_call_attempt) if governance is not None else None,
                status=status,
                response_data=response_data,
                error=error,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                token_usage=token_usage,
            )
            if governance is not None and llm_call_attempt is not None:
                governance.after_call(llm_call_attempt, call.call_id)
            return call
        created_at = governance.timestamp_for_outcome(llm_call_attempt) if governance is not None else None
        if self._operation_id is not None:
            call = self._execution.record_operation_call(
                effect_class=effect_class,
                coordination_token=self._require_coordination_token(),
                operation_id=self._operation_id,
                call_index=call_index,
                call_type=call_type,
                status=status,
                request_data=request_data,
                response_data=response_data,
                error=error,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                approved_prompt_artifact_hash=approved_prompt_artifact_hash,
                token_usage=token_usage,
                source_call_id=source_call_id,
                call_id=llm_call_attempt if source_call_id is None and call_type is CallType.LLM else None,
                created_at=created_at,
            )
            if governance is not None and llm_call_attempt is not None:
                governance.after_call(llm_call_attempt, call.call_id)
            return call
        if self._state_id is None:
            raise FrameworkBugError("Audited client has neither state_id nor operation_id")
        call = self._execution.record_call(
            effect_class=effect_class,
            member_token=self._require_member_token(),
            work_item=self._require_work_item(),
            state_id=self._state_id,
            call_index=call_index,
            call_type=call_type,
            status=status,
            request_data=request_data,
            response_data=response_data,
            error=error,
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            approved_prompt_artifact_hash=approved_prompt_artifact_hash,
            token_usage=token_usage,
            source_call_id=source_call_id,
            call_id=llm_call_attempt if source_call_id is None and call_type is CallType.LLM else None,
            created_at=created_at,
        )
        if governance is not None and llm_call_attempt is not None:
            governance.after_call(llm_call_attempt, call.call_id)
        return call

    def _acquire_rate_limit(self, *, timing: CallTiming) -> None:
        """The registry binds the operator's wait cap and the run's shutdown signal."""
        acquire_rate_limit(self._limiter, timing=timing)

    def update_call_context(
        self, state_id: str, token_id: str | None = None, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem
    ) -> None:
        """Update the per-call audit scoping on a shared client.

        Used by providers that reuse a single client instance across multiple
        rows (e.g., AzureSearchProvider). Safe because row processing is serial
        within a transform — no concurrent calls to this method.

        Args:
            state_id: New state_id for subsequent calls
            token_id: New token_id for subsequent calls (None to clear)
        """
        self._state_id = state_id
        self._operation_id = None
        self._token_id = token_id
        self._member_token = member_token
        self._work_item = work_item
        self._coordination_token = None

    def update_operation_call_context(self, operation_id: str, *, coordination_token: CoordinationToken) -> None:
        """Update the audit scoping to an operation parent."""
        self._state_id = None
        self._operation_id = operation_id
        self._token_id = None
        self._coordination_token = coordination_token
        self._member_token = None
        self._work_item = None

    def close(self) -> None:
        """Release any resources held by the client.

        Default implementation is a no-op. Subclasses may override
        to close underlying connections or resources.
        """
        pass
