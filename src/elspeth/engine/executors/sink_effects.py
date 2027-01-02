"""Caller-level coordinator for durable, recoverable sink effects.

The coordinator is the only production boundary allowed to invoke an
effect-capable sink's inspection, reconciliation, or commit methods.  Every
possibly observable call is bracketed by the durable sink-effect ledger and
final publication is committed atomically with the pipeline audit outcome.
"""

from __future__ import annotations

import json
import logging
import math
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import ClassVar, Final, Literal, Protocol, cast, overload

import rfc8785

import elspeth.contracts.errors as contract_errors
from elspeth.contracts.audit import SinkEffect, SinkEffectAttempt, SinkEffectMemberRecord, TokenOutcome
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import CallType, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import FrameworkBugError, LimiterWaitExceeded, LimiterWaitInterrupted, RunLeadershipLostError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import canonical_json, canonical_json_loads, stable_hash
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.limiter_wait import LimiterWaitClock, cancel_limiter_waits_on, exclude_limiter_waits
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.sink_effect_http import (
    SinkEffectHTTPBindContext,
    SinkEffectHTTPEnvironment,
    SinkEffectHTTPPost,
    SinkEffectHTTPPostFactory,
)
from elspeth.contracts.sink_effect_timing import (
    MemberCallMeasurements,
    MemberCallTiming,
    are_error_answers,
    member_call_timing,
    only_throttled,
)
from elspeth.contracts.sink_effects import (
    FirstPublicationCapability,
    FreshMemberReconcileCapability,
    MemberSinkEffectCapability,
    ReplanningSinkEffectCapability,
    RestagingSinkEffectCapability,
    RestrictedSinkEffectContext,
    SinkEffectAttemptAction,
    SinkEffectAttemptRefusal,
    SinkEffectAttemptRequest,
    SinkEffectAttemptResult,
    SinkEffectAttemptState,
    SinkEffectAuditContextCapability,
    SinkEffectAuditExportSnapshotInput,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectFinalizationMember,
    SinkEffectFinalizationResult,
    SinkEffectFinalizeRequest,
    SinkEffectInputKind,
    SinkEffectInspection,
    SinkEffectInspectionRequest,
    SinkEffectLease,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileKind,
    SinkEffectReconcileResult,
    SinkEffectReservationRequest,
    SinkEffectResponseLostCause,
    SinkEffectRole,
    SinkEffectRoutingContext,
    SinkEffectState,
    UncertainWrite,
    guard_publication_wait,
)
from elspeth.core.clock import Clock
from elspeth.core.landscape.errors import LandscapeRecordError, SinkEffectLeaseLiveError, SinkEffectPredecessorOpenError
from elspeth.core.landscape.execution.result_payloads import hold_sink_member
from elspeth.core.landscape.execution.sink_effect_attempt_results import (
    SinkEffectReturnedResult,
    decode_sink_effect_returned_result,
    encode_sink_effect_returned_result,
)
from elspeth.core.landscape.execution.sink_effect_chain import decode_sink_effect_plan
from elspeth.core.landscape.execution.sink_effect_identity import compute_pipeline_membership_hash
from elspeth.core.landscape.execution.sink_effect_lifecycle import SinkDeliveryAlreadyBegun, error_answers
from elspeth.core.landscape.execution.sink_effects import SinkEffectRepository
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.sink_effect_diagnostics import (
    OutputRowRanges,
    attempt_reference,
    reconcile_request_hash,
    reconcile_verdict,
    uncertain_write,
    uncertainty_message,
)
from elspeth.core.landscape.unanswered import store_unanswered_reason
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine._tier_1_chain import raise_keeping_own_links
from elspeth.engine.admission import shutdown_requested, uncapped_calls
from elspeth.engine.clock import DEFAULT_CLOCK, SystemClock

logger = logging.getLogger(__name__)

# Resolution of the clock the repository measures lease validity against:
# SQLite's CURRENT_TIMESTAMP is whole-second (ADR-047), so a reported
# remaining validity of N seconds means the lease lapses inside [N, N + 1).
_LANDSCAPE_CLOCK_RESOLUTION_SECONDS = 1.0

# A stopped run can still publish finished rows if the file becomes free.
_FILE_LOCK_GRACE_SECONDS = 5.0

# The exception types that refuse a returned provider result's content, and
# only those. That content carries the external system's answer to the
# sink's call, so it is Tier 3 data: the evidence bound, credential scan and
# ordinal partition in contracts/sink_effects.py refuse it with ValueError
# (canonical JSON's own refusals are ValueError subclasses), and the
# precomputed-reconcile check below with LandscapeRecordError. A refusal of
# that data is RESULT_REFUSED. TypeError is deliberately absent: on this path
# it is raised for values the executor itself supplies, and the encoder's one
# TypeError means a sink plugin returned an object outside the closed result
# union. Both are ELSPETH bugs in our own code (the executor or the plugin),
# not refusals of data, so like any exception other than these two they keep
# the unrecorded classification, which asserts nothing, and re-raise.
# The exact refusal types whose own name is recorded. Any other subclass
# records the matching refusal base to stay in the lifecycle's closed set.
_NAMED_RESULT_REFUSALS: Final[frozenset[type[Exception]]] = frozenset(
    {ValueError, LandscapeRecordError, rfc8785.CanonicalizationError, rfc8785.IntegerDomainError, rfc8785.FloatDomainError}
)


def _refusal_type_name(exc: LandscapeRecordError | ValueError) -> str:
    """Use the exact approved type or its refusal base, chosen by identity."""
    if type(exc) in _NAMED_RESULT_REFUSALS:
        return type(exc).__name__
    return LandscapeRecordError.__name__ if isinstance(exc, LandscapeRecordError) else ValueError.__name__


class SinkEffectExecutionSeam(StrEnum):
    """Deterministic crash seams at durable coordinator boundaries."""

    BEFORE_RESERVATION = "before_reservation"
    AFTER_RESERVATION = "after_reservation"
    AFTER_PREPARATION_CLAIM = "after_preparation_claim"
    AFTER_INSPECTION = "after_inspection"
    AFTER_PLAN_CAS = "after_plan_cas"
    BEFORE_EFFECT = "before_effect"
    AFTER_EFFECT_BEFORE_RETURN = "after_effect_before_return"
    AFTER_RETURN_BEFORE_FINALIZE = "after_return_before_finalize"
    AFTER_FINALIZE_BEFORE_RESPONSE = "after_finalize_before_response"


class _MemberCheck(StrEnum):
    """What the target can establish about this member."""

    DELIVERY_STATUS = "delivery_status"
    FRESH_RECORD = "fresh_record"
    CURRENT_RECORD = "current_record"


class SinkEffectInjectedFault(RuntimeError):
    """Test-only crash signal raised by a configured execution seam."""

    def __init__(self, seam: SinkEffectExecutionSeam) -> None:
        self.seam = seam
        super().__init__(f"injected sink-effect fault at {seam.value}")


class SinkEffectUnknownError(RuntimeError):
    """Raised when reconciliation cannot prove whether publication happened."""

    def __init__(self, writes: Sequence[UncertainWrite], *, finished: bool = False, waiting: str = "") -> None:
        self.writes = tuple(writes)
        self.effect_id = self.writes[0].effect_id
        self.web_message = uncertainty_message(self.writes, web=True, finished=finished, waiting=waiting)
        super().__init__(uncertainty_message(self.writes, web=False, finished=finished, waiting=waiting))


class _OutputNote(str):
    """Only this Web-safe note may cross the boundary to a client."""


def note_uncertain_outputs(error: BaseException, writes: Sequence[UncertainWrite], waiting: str = "") -> None:
    error.add_note(_OutputNote(uncertainty_message(writes, web=True, waiting=waiting)))


def output_notes(error: BaseException) -> str:
    """Include notes on a translated stop, without relaying arbitrary exception text."""
    notes: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        match current:
            case BaseException(__notes__=attached):
                notes.extend(note for note in attached if isinstance(note, _OutputNote))
        current = current.__cause__
    return " ".join(notes)


class SinkOutputHeldError(RuntimeError):
    """These rows need an output whose earlier write is still open."""

    def __init__(self, output: str, tokens: Sequence[str]) -> None:
        self.output = output
        self.tokens = tuple(tokens)
        super().__init__(output)


class SinkEffectPredecessorPending(RuntimeError):
    """Raised when the effect's stream predecessor has not finalized yet."""


class SinkEffectLeaseHeld(RuntimeError):
    """Raised when another worker's live lease or preparation claim covers the effect.

    The holder must be left alone (see the sink-effect recovery runbook); the
    contended effect becomes actionable again once the holder finalizes or its
    lease expires and takeover fences the generation.
    """


class _SinkEffectLeaseHeartbeat:
    """Keep one preparation or execution lease live during adapter I/O.

    Every beat is a fenced Landscape verb (ADR-048), so the leader token
    travels as a parameter: the background thread receives it as its thread
    argument and the synchronous refresh takes it from its caller. A beat
    that finds the seat deposed fails the heartbeat exactly like any other
    repository refusal.
    """

    def __init__(
        self,
        *,
        effects: SinkEffectRepository,
        claim: SinkEffectLease,
        ttl: timedelta,
        coordination_token: CoordinationToken,
        claim_started: float | None = None,
        shutdown_event: threading.Event | None = None,
        check_wait_interruptions: Callable[[], None] | None = None,
    ) -> None:
        self._effects = effects
        self._claim = claim
        self._shutdown_event = shutdown_event
        self._check_wait_interruptions = check_wait_interruptions
        self._ttl = ttl
        # Count from the start of the confirmed request so time spent waiting
        # for its reply cannot extend the retry window. Both renewal paths
        # share it, even if their replies arrive out of order.
        self._deadline_lock = threading.Lock()
        self._retry_until = (time.monotonic() if claim_started is None else claim_started) + ttl.total_seconds()
        self._interval_seconds = max(ttl.total_seconds() / 3, 0.001)
        self._stop_event = threading.Event()
        self._failed_event = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run,
            args=(coordination_token,),
            daemon=True,
            name=f"sink-effect-heartbeat:{claim.effect_id[:8]}",
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join()

    def stop_at_the_end_of_its_work(self) -> None:
        """Stop the renewal in the ``finally`` of the work it covered.

        When an error ends that work, a finding that the renewal stored is on
        no chain of it. The finding then leaves in the error's place, with the
        error as its context. A Tier-1 error or an exit request stays as it is.

        A finding that already has a context of its own, other than its cause,
        keeps it: it leaves with its own links, and a note names the kind of
        error that ended the work.
        """
        self.stop()
        pending = sys.exception()
        finding = self._error
        if (
            not isinstance(pending, Exception)
            or isinstance(pending, contract_errors.TIER_1_ERRORS)
            or not isinstance(finding, contract_errors.TIER_1_ERRORS)
        ):
            return
        own_context = finding.__context__
        if own_context is None or own_context is finding.__cause__ or own_context is pending:
            raise finding
        finding.add_note(f"The work that this lease renewal covered had ended with {type(pending).__name__}.")
        raise_keeping_own_links(finding)

    @property
    def failure_event(self) -> threading.Event:
        """Wake any queued member whose lease renewal failed."""
        return self._failed_event

    def check_and_raise(self) -> None:
        if not self._failed_event.is_set():
            return
        if self._error is None:  # pragma: no cover - Event publication orders the stored error first
            raise LandscapeRecordError("sink effect preparation heartbeat failed without an error")
        raise self._error

    def refresh_and_check(self, *, coordination_token: CoordinationToken) -> None:
        """Synchronously prove authority after an observable adapter call."""
        self.check_and_raise()
        self._renew(coordination_token, background=False)
        self.check_and_raise()

    def _renew(self, coordination_token: CoordinationToken, *, background: bool) -> None:
        retry = False
        while True:
            started = time.monotonic()
            try:
                self._effects.heartbeat_lease(
                    self._claim.effect_id,
                    owner=self._claim.owner,
                    generation=self._claim.generation,
                    ttl=self._ttl,
                    coordination_token=coordination_token,
                    retry=retry,
                )
                with self._deadline_lock:
                    self._retry_until = max(self._retry_until, started + self._ttl.total_seconds())
                return
            except Exception as exc:
                if store_unanswered_reason(exc) is None:
                    raise
                if self._check_wait_interruptions is not None:
                    self._check_wait_interruptions()
                remaining = self._retry_until - time.monotonic()
                if remaining <= 0:
                    raise
                delay = min(0.05, self._interval_seconds, remaining)
                retired = False
                if background:
                    # Finalization retires this thread before its own last
                    # synchronous renewal. Retirement must not stop that one.
                    retired = self._stop_event.wait(delay)
                elif self._shutdown_event is not None:
                    self._shutdown_event.wait(delay)
                else:
                    self._failed_event.wait(delay)
                if self._check_wait_interruptions is not None:
                    self._check_wait_interruptions()
                if retired:
                    return
                self.check_and_raise()
                if time.monotonic() >= self._retry_until:
                    raise
                # An unanswered read grants no time. The retry itself checks
                # expiry, owner and generation under the store's row lock.
                try:
                    validity = self._effects.lease_validity_seconds(self._claim.effect_id)
                except Exception as read_error:
                    if store_unanswered_reason(read_error) is None:
                        raise
                else:
                    if validity is None:
                        raise
                if self._check_wait_interruptions is not None:
                    self._check_wait_interruptions()
                if time.monotonic() >= self._retry_until:
                    raise
                retry = True

    def _run(self, coordination_token: CoordinationToken) -> None:
        while not self._stop_event.wait(self._interval_seconds):
            try:
                self._renew(coordination_token, background=True)
            except BaseException as exc:
                self._error = exc
                self._failed_event.set()
                return


class _SinkEffectAdapter(Protocol):
    effect_call_type: ClassVar[CallType]

    def inspect_effect(
        self,
        request: SinkEffectInspectionRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectInspection: ...

    def prepare_effect(
        self,
        request: SinkEffectPrepareRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectPlan: ...

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult: ...

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult: ...


class _MemberSinkEffectAdapter(_SinkEffectAdapter, Protocol):
    def commit_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectCommitResult: ...

    def reconcile_member_effect(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectReconcileResult: ...


class _RestagingSinkEffectAdapter(_SinkEffectAdapter, Protocol):
    """Opt-in capability for sinks whose staged bodies live in a spool.

    Spool files can be lost while the durable plan survives (reboot,
    container restart, tmp-cleaner); restage re-derives the body from the
    effect input and verifies it against the plan before commit runs.
    """

    def restage_effect(
        self,
        plan: SinkEffectPlan,
        effect_input: SinkEffectPipelineMembersInput,
        ctx: RestrictedSinkEffectContext,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class SinkEffectExecutionRequest:
    """Complete caller-owned input needed to execute and finalize one effect."""

    reservation: SinkEffectReservationRequest
    effect_input: SinkEffectPipelineMembersInput | SinkEffectAuditExportSnapshotInput
    finalization_members: Sequence[SinkEffectFinalizationMember]

    def __post_init__(self) -> None:
        if type(self.reservation) is not SinkEffectReservationRequest:
            raise TypeError("reservation must be exact SinkEffectReservationRequest")
        if not isinstance(self.effect_input, (SinkEffectPipelineMembersInput, SinkEffectAuditExportSnapshotInput)):
            raise TypeError("effect_input must be a closed sink-effect input value")
        if self.effect_input.input_kind is not self.reservation.input_kind:
            raise ValueError("effect_input kind must equal reservation input kind")
        members = tuple(self.finalization_members)
        if any(type(member) is not SinkEffectFinalizationMember for member in members):
            raise TypeError("finalization_members must contain exact SinkEffectFinalizationMember values")
        if tuple(member.ordinal for member in members) != tuple(sorted({member.ordinal for member in members})):
            raise ValueError("finalization member ordinals must be unique and ascending")
        object.__setattr__(self, "finalization_members", members)
        freeze_fields(self, "finalization_members")


class SinkEffectCoordinator:
    """Drive reservation, intent, external I/O, recovery, and finalization.

    The coordinator acts for one leader seat: ``coordination_token`` is bound
    at construction and handed by value, as a parameter, to every method
    that reaches a fenced sink-effect verb (ADR-048). It is never re-derived
    from the database and never rebound.
    """

    def __init__(
        self,
        *,
        factory: RecorderFactory,
        worker_id: str,
        coordination_token: CoordinationToken,
        lease_ttl: timedelta = timedelta(minutes=5),
        fault_hook: Callable[[SinkEffectExecutionSeam], None] | None = None,
        clock: Clock = DEFAULT_CLOCK,
        sleep: Callable[[float], None] | None = None,
        poll_interval: float = 0.5,
        shutdown_event: threading.Event | None = None,
        check_coordination_latch: Callable[[], None] | None = None,
        make_shutdown_error: Callable[[], BaseException] | None = None,
        http_post_factory: SinkEffectHTTPPostFactory | None = None,
        http_environment: SinkEffectHTTPEnvironment | None = None,
        bind_original_headers: Callable[[SchemaContract], None] | None = None,
    ) -> None:
        if not isinstance(factory, RecorderFactory):
            raise TypeError("factory must be RecorderFactory")
        if type(worker_id) is not str or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        if type(coordination_token) is not CoordinationToken:
            raise TypeError("coordination_token must be exact CoordinationToken")
        if type(lease_ttl) is not timedelta or lease_ttl <= timedelta(0):
            raise ValueError("lease_ttl must be a positive timedelta")
        if type(poll_interval) not in {int, float}:
            raise TypeError("poll_interval must be a positive finite number")
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("poll_interval must be a positive finite number")
        self._factory = factory
        self._effects = factory.execution.sink_effects
        self._worker_id = worker_id
        self._coordination_token = coordination_token
        self._lease_ttl = lease_ttl
        self._fault_hook = fault_hook
        self._clock = clock
        # Waiting goes through the clock the deadline is measured on, so a
        # controlled clock advances instead of blocking the worker. The
        # shutdown-event wait below is a wall-clock primitive and is used
        # only when the clock is the real one; a controlled clock still sees
        # the event at the next poll via _check_wait_interruptions.
        self._sleep = sleep if sleep is not None else clock.sleep
        self._wait_on_shutdown_event = sleep is None and isinstance(clock, SystemClock)
        self._poll_interval = float(poll_interval)
        self._shutdown_event = shutdown_event
        self._check_coordination_latch = check_coordination_latch
        self._make_shutdown_error = make_shutdown_error
        if (http_post_factory is None) != (http_environment is None):
            raise TypeError("HTTP factory and environment must be supplied together")
        if http_post_factory is not None and not isinstance(http_post_factory, SinkEffectHTTPPostFactory):
            raise TypeError("http_post_factory must be a nominal SinkEffectHTTPPostFactory")
        if http_environment is not None and type(http_environment) is not SinkEffectHTTPEnvironment:
            raise TypeError("http_environment must be exact SinkEffectHTTPEnvironment")
        self._http_post_factory = http_post_factory
        self._http_environment = http_environment
        self._bind_original_headers = bind_original_headers

    def execute(
        self,
        request: SinkEffectExecutionRequest,
        sink: _SinkEffectAdapter,
    ) -> SinkEffectFinalizationResult:
        """Execute once, preserving immediate lease and predecessor refusals."""
        return self._execute(request, sink, wait_for_lease=False, coordination_token=self._coordination_token)

    def execute_with_lease_wait(
        self,
        request: SinkEffectExecutionRequest,
        sink: _SinkEffectAdapter,
    ) -> SinkEffectFinalizationResult:
        """Execute with one fixed TTL-derived budget shared by predecessor and live-lease waits."""
        return self._execute(request, sink, wait_for_lease=True, coordination_token=self._coordination_token)

    def _execute(
        self,
        request: SinkEffectExecutionRequest,
        sink: _SinkEffectAdapter,
        *,
        wait_for_lease: bool,
        coordination_token: CoordinationToken,
    ) -> SinkEffectFinalizationResult:
        if type(request) is not SinkEffectExecutionRequest:
            raise TypeError("request must be exact SinkEffectExecutionRequest")

        if type(request.effect_input) is SinkEffectPipelineMembersInput:
            proposed = {m.token_id: m.payload_hash for m in request.effect_input.members}
            reserved = {m.token_id: m.payload_hash for m in request.reservation.members}
            if len(proposed) != len(request.effect_input.members) or proposed != reserved:
                raise LandscapeRecordError("sink effect input differs from the reserved member payloads")
        self._persist_pipeline_member_payloads(request.effect_input)
        self._fault(SinkEffectExecutionSeam.BEFORE_RESERVATION)
        reservation = self._effects.reserve(request.reservation, coordination_token=coordination_token)
        self._fault(SinkEffectExecutionSeam.AFTER_RESERVATION)
        effect_ids = (*reservation.finalized_effect_ids, *reservation.open_effect_ids)
        if reservation.new_effect is not None:
            effect_ids = (*effect_ids, reservation.new_effect.effect_id)
        effect_ids = tuple(dict.fromkeys(effect_ids))
        if not effect_ids:
            raise LandscapeRecordError("sink effect reservation returned no effect partition")
        effects = sorted(
            (self._require_effect(effect_id) for effect_id in effect_ids),
            key=lambda effect: (
                effect.stream_id is None,
                -1 if effect.stream_sequence is None else effect.stream_sequence,
                effect.effect_id,
            ),
        )
        results: list[SinkEffectFinalizationResult] = []
        wait_deadline: float | None = None
        for effect in effects:
            while True:
                refreshed = self._require_effect(effect.effect_id)
                if refreshed.state is SinkEffectState.FINALIZED:
                    if type(request.effect_input) is SinkEffectPipelineMembersInput and any(
                        member.routing_context is not None
                        and (member.routing_context.error_reason is not None or member.routing_context.disposition_reason is not None)
                        for member in request.effect_input.members
                    ):
                        durable_members = self._effects.get_members(refreshed.effect_id)
                        restored = self._restore_routing_context_members(
                            refreshed,
                            durable_members,
                            include_error_reason=any(
                                member.routing_context is not None and member.routing_context.error_reason is not None
                                for member in request.effect_input.members
                            ),
                            include_disposition_reason=any(
                                member.routing_context is not None and member.routing_context.disposition_reason is not None
                                for member in request.effect_input.members
                            ),
                        )
                        restored_by_token = {member.token_id: member for member in restored}
                        for member in request.effect_input.members:
                            if (
                                member.token_id in restored_by_token
                                and member.pending_identity_hash != restored_by_token[member.token_id].pending_identity_hash
                            ):
                                raise LandscapeRecordError("readable sink routing context disagrees with finalized membership identity")
                    results.append(self._load_finalized(refreshed.effect_id))
                    break
                try:
                    paths = isinstance(sink, SinkEffectAuditContextCapability) and sink.requires_terminal_path
                    partition_request = self._request_for_effect(refreshed, request, include_paths=paths)
                    results.append(self._execute_effect(refreshed, partition_request, sink, coordination_token=coordination_token))
                except SinkEffectLeaseHeld as exc:
                    if not wait_for_lease:
                        raise
                    wait_deadline = self._wait_until_effect_actionable(
                        effect_id=refreshed.effect_id,
                        deadline=wait_deadline,
                        original_error=exc,
                    )
                    continue
                except SinkEffectPredecessorPending as exc:
                    if not wait_for_lease:
                        raise
                    wait_deadline = self._wait_until_predecessor_finalized(
                        effect_id=refreshed.effect_id,
                        deadline=wait_deadline,
                        original_error=exc,
                    )
                    continue
                break
        return results[-1]

    def _wait_until_predecessor_finalized(
        self,
        *,
        effect_id: str,
        deadline: float | None,
        original_error: SinkEffectPredecessorPending,
    ) -> float | None:
        """Poll the predecessor chain within the same fixed TTL-derived budget."""
        while True:
            self._check_wait_interruptions()
            effect = self._require_effect(effect_id)
            predecessor_id = effect.predecessor_effect_id
            seen = {effect.effect_id}
            pending = False
            while predecessor_id is not None:
                if predecessor_id in seen:
                    raise LandscapeRecordError("sink effect predecessor chain is cyclic")
                seen.add(predecessor_id)
                predecessor = self._effects.get_effect(predecessor_id)
                if predecessor is None:
                    raise LandscapeRecordError("sink effect predecessor disappeared")
                if predecessor.state is not SinkEffectState.FINALIZED:
                    pending = True
                    break
                predecessor_id = predecessor.predecessor_effect_id
            if not pending:
                return deadline

            monotonic_now = self._clock.monotonic()
            if deadline is None:
                deadline = monotonic_now + self._lease_ttl.total_seconds() + self._poll_interval
            if monotonic_now >= deadline:
                logger.warning(
                    "Bounded sink-effect predecessor wait exhausted for effect %s (lease_ttl_seconds=%.3f, poll_interval_seconds=%.3f)",
                    effect.effect_id,
                    self._lease_ttl.total_seconds(),
                    self._poll_interval,
                )
                raise original_error

            sleep_seconds = min(self._poll_interval, deadline - monotonic_now)
            if sleep_seconds <= 0.0:  # pragma: no cover - guarded by deadline check
                raise LandscapeRecordError("sink-effect predecessor wait produced a non-positive poll interval")
            if self._shutdown_event is not None and self._wait_on_shutdown_event:
                self._shutdown_event.wait(timeout=sleep_seconds)
            else:
                self._sleep(sleep_seconds)

    def _wait_until_effect_actionable(
        self,
        *,
        effect_id: str,
        deadline: float | None,
        original_error: SinkEffectLeaseHeld,
    ) -> float | None:
        """Poll strict repository state until finalize/retry, cancellation, or timeout."""
        while True:
            self._check_wait_interruptions()
            effect = self._require_effect(effect_id)
            remaining_validity = self._held_lease_remaining_seconds(effect)
            if remaining_validity is None:
                return deadline

            monotonic_now = self._clock.monotonic()
            if deadline is None:
                # The repository reports validity against Landscape database
                # time, whole-second on SQLite (ADR-047): "N seconds remain"
                # means [N, N + 1), and the takeover needs the database clock
                # strictly PAST the deadline, so a lease stamped at whole
                # second S with TTL T is held until second S + T + 1. The
                # budget therefore carries one clock resolution ABOVE the
                # remaining validity.
                #
                # The cap is the TTL rounded up to that same resolution.
                # Capping at the raw TTL assumes a lease cannot outlive the TTL
                # it was asked for, and on a quantised clock it always can:
                # that assumption cost nine recovery resumes once already,
                # patched then by adding a resolution on top of the wrong cap
                # rather than correcting it.
                #
                # The constant is the COARSEST resolution across dialects, and
                # the executor holds no connection to ask for the live one. On
                # SQLite it is exact: the cap is what
                # ``sink_effect_lifecycle._aligned_lease_ttl`` stamps. On
                # PostgreSQL the repository rounds to a microsecond, so a
                # fractional TTL leaves the cap up to a second high -- slack in
                # the safe direction, since remaining validity is measured on
                # the database clock and still bounds the wait. Either way
                # remaining validity never exceeds the cap, so the cap binds
                # only on a corrupt deadline.
                quantised_ttl = (
                    math.ceil(self._lease_ttl.total_seconds() / _LANDSCAPE_CLOCK_RESOLUTION_SECONDS) * _LANDSCAPE_CLOCK_RESOLUTION_SECONDS
                )
                initial_budget = min(quantised_ttl, remaining_validity) + _LANDSCAPE_CLOCK_RESOLUTION_SECONDS
                # Repository takeover is deliberately strict (expires_at < now).
                # One bounded poll interval permits the final authority check to
                # cross an exact equality without introducing an open-ended wait.
                deadline = monotonic_now + initial_budget + self._poll_interval
                logger.warning(
                    "The run waits for at most %d s for an output write that a worker which may have ended still holds.",
                    math.ceil(deadline - monotonic_now),
                )
            if monotonic_now >= deadline:
                logger.warning(
                    "Bounded sink-effect lease wait exhausted for effect %s in state %s "
                    "(lease_ttl_seconds=%.3f, poll_interval_seconds=%.3f)",
                    effect.effect_id,
                    effect.state.value,
                    self._lease_ttl.total_seconds(),
                    self._poll_interval,
                )
                raise original_error

            sleep_seconds = min(self._poll_interval, deadline - monotonic_now)
            if sleep_seconds <= 0.0:  # pragma: no cover - guarded by deadline check
                raise LandscapeRecordError("sink-effect lease wait produced a non-positive poll interval")
            if self._shutdown_event is not None and self._wait_on_shutdown_event:
                self._shutdown_event.wait(timeout=sleep_seconds)
            else:
                self._sleep(sleep_seconds)

    def _held_lease_remaining_seconds(self, effect: SinkEffect) -> float | None:
        """Return live foreign validity, or ``None`` when existing execute may retry."""
        if effect.state in {SinkEffectState.FINALIZED, SinkEffectState.PREPARED}:
            return None
        if effect.state not in {SinkEffectState.RESERVED, SinkEffectState.IN_FLIGHT}:
            raise LandscapeRecordError(f"sink effect wait cannot poll unsupported state {effect.state.value!r}")
        if effect.lease_owner == self._worker_id:
            return None
        if effect.state is SinkEffectState.RESERVED and effect.lease_owner is None:
            return None
        if (
            effect.lease_owner is None
            or not effect.lease_owner.strip()
            or len(effect.lease_owner) > 128
            or effect.lease_expires_at is None
            or effect.lease_heartbeat_at is None
        ):
            raise LandscapeRecordError("sink effect wait encountered incomplete lease authority")
        expires_at = self._utc(effect.lease_expires_at)
        heartbeat_at = self._utc(effect.lease_heartbeat_at)
        if expires_at <= heartbeat_at:
            raise LandscapeRecordError("sink effect wait encountered non-positive lease validity")
        # Remaining validity is measured on Landscape database time (ADR-047),
        # the clock the repository's takeover decides against; this process
        # clock only paces the polls.
        return self._effects.lease_validity_seconds(effect.effect_id)

    def _check_wait_interruptions(self) -> None:
        # Authority first: a caller that no longer holds the run raises the
        # same signal as a stop, and its refusal is the answer then.
        self._guard_external_effect()
        if self._shutdown_event is not None and self._shutdown_event.is_set():
            if self._make_shutdown_error is None:
                raise InterruptedError("shutdown requested during sink-effect lease wait")
            raise self._make_shutdown_error()

    def _guard_external_effect(self) -> None:
        """Poll caller authority immediately before an external-effect cohort."""
        if self._check_coordination_latch is not None:
            self._check_coordination_latch()

    def _guard_export_result(self, input_kind: SinkEffectInputKind) -> None:
        """A re-drive can lose renewal confirmation during an external call.

        Leave the intent for a fresh export leader to reconcile. The durable
        write itself still checks expiry and ownership under the seat lock.
        """
        if input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT:
            self._guard_external_effect()

    def _member_attempt_context(
        self,
        attempt: SinkEffectAttempt,
        ctx: RestrictedSinkEffectContext,
        heartbeat: _SinkEffectLeaseHeartbeat,
        *,
        coordination_token: CoordinationToken,
    ) -> tuple[RestrictedSinkEffectContext, Callable[[], None]]:
        active = threading.Event()
        active.set()
        admitted = False

        def before_send() -> None:
            nonlocal admitted
            if not active.is_set():
                raise FrameworkBugError("HTTP attempt authority was revoked")
            self._check_wait_interruptions()
            heartbeat.refresh_and_check(coordination_token=coordination_token)
            self._guard_external_effect()
            if self._http_post_factory is None and attempt.call_kind == CallType.HTTP.value and not admitted:
                self._effects.begin_attempt(attempt, coordination_token=coordination_token)
                admitted = True

        try:
            if self._http_post_factory is None:
                return replace(ctx, before_send=before_send), active.clear
            environment = self._http_environment
            if environment is None:
                raise FrameworkBugError("HTTP attempt is missing its executor environment")
            capability = self._require_attempt_http_post(
                self._http_post_factory.bind(
                    SinkEffectHTTPBindContext(
                        recorder=self._factory.execution,
                        run_id=ctx.run_id,
                        operation_id=ctx.operation_id,
                        coordination_token=coordination_token,
                        telemetry_emit=environment.telemetry_emit,
                        rate_limit_registry=environment.rate_limit_registry,
                        before_send=before_send,
                    )
                )
            )
            return replace(ctx, http_post=capability, before_send=before_send), active.clear
        except BaseException:
            active.clear()
            raise

    @staticmethod
    def _require_attempt_http_post(capability: object) -> SinkEffectHTTPPost:
        if not isinstance(capability, SinkEffectHTTPPost):
            raise FrameworkBugError("HTTP factory returned a non-nominal attempt capability")
        return capability

    def _execute_effect(
        self,
        effect: SinkEffect,
        request: SinkEffectExecutionRequest,
        sink: _SinkEffectAdapter,
        *,
        coordination_token: CoordinationToken,
    ) -> SinkEffectFinalizationResult:
        self._require_predecessor(effect)
        if effect.predecessor_effect_id is not None and self._bind_original_headers is not None:
            # A different worker may have reserved and finalized a predecessor
            # after we bound our own batch's names but before our reservation.
            _, contract = self._factory.data_flow.get_node_contracts(effect.run_id, effect.sink_node_id)
            if contract is None:
                raise LandscapeRecordError("original-header sink effect is missing its output contract")
            self._bind_original_headers(contract)
        ctx = self._context(effect)
        result = self._plan_and_execute(effect, request, sink, ctx, may_replan=True, coordination_token=coordination_token)
        if result is None:
            # The target changed after it was inspected, and the write replaces
            # it anyway. One new look is enough: it is taken now.
            effect = self._require_effect(effect.effect_id)
            result = self._plan_and_execute(effect, request, sink, ctx, may_replan=False, coordination_token=coordination_token)
        if result is None:
            raise LandscapeRecordError("sink effect reopened a plan without authority to replan")
        return result

    def _unknown_write(self, plan: SinkEffectPlan, request: SinkEffectExecutionRequest, reference: str) -> SinkEffectUnknownError:
        name = request.finalization_members[0].sink_name if request.finalization_members else "audit export"
        if name is None:
            name = request.reservation.sink_node_id
        write = uncertain_write(plan, name, self._effects.get_members(plan.effect_id), reference=reference)
        return SinkEffectUnknownError((write,))

    def _plan_and_execute(
        self,
        effect: SinkEffect,
        request: SinkEffectExecutionRequest,
        sink: _SinkEffectAdapter,
        ctx: RestrictedSinkEffectContext,
        *,
        may_replan: bool,
        coordination_token: CoordinationToken,
    ) -> SinkEffectFinalizationResult | None:
        """Execute the effect, or reopen its plan and return None when the target must be inspected again."""
        plan = self._prepare(effect, request, sink, ctx, coordination_token=coordination_token)
        self._require_plan_members(plan, len(request.finalization_members))
        effect = self._require_effect(effect.effect_id)
        if effect.state is SinkEffectState.FINALIZED:
            return self._load_finalized(effect.effect_id)

        if plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION and not self._needs_new_plan(effect, plan, request, sink):
            result = self._finalize_no_publication(effect, plan, request, coordination_token=coordination_token)
            self._fault(SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE)
            return result

        claim_started = time.monotonic()
        lease = self._lease(effect, coordination_token=coordination_token)
        heartbeat = _SinkEffectLeaseHeartbeat(
            effects=self._effects,
            claim=lease,
            claim_started=claim_started,
            ttl=self._lease_ttl,
            coordination_token=coordination_token,
            shutdown_event=self._shutdown_event,
            check_wait_interruptions=self._check_wait_interruptions,
        )
        heartbeat.start()
        try:
            executed = self._execute_effect_under_lease(
                may_replan=may_replan,
                effect=effect,
                request=request,
                sink=sink,
                ctx=ctx,
                plan=plan,
                lease=lease,
                heartbeat=heartbeat,
                coordination_token=coordination_token,
            )
        finally:
            heartbeat.stop_at_the_end_of_its_work()
        # A heartbeat failure captured after the last in-flight
        # refresh_and_check would otherwise ride out inside the stopped
        # thread: authority was in doubt during the window, so the outcome
        # must not be reported as a clean success.
        heartbeat.check_and_raise()
        return executed

    def _execute_effect_under_lease(
        self,
        *,
        may_replan: bool,
        effect: SinkEffect,
        request: SinkEffectExecutionRequest,
        sink: _SinkEffectAdapter,
        ctx: RestrictedSinkEffectContext,
        plan: SinkEffectPlan,
        lease: SinkEffectLease,
        heartbeat: _SinkEffectLeaseHeartbeat,
        coordination_token: CoordinationToken,
    ) -> SinkEffectFinalizationResult | None:
        self._close_abandoned_attempts(
            effect.effect_id,
            actions=(SinkEffectAttemptAction.COMMIT, SinkEffectAttemptAction.RECONCILE),
            recovery_lease=lease,
            coordination_token=coordination_token,
        )
        if self._is_member_effect_adapter(sink, request.effect_input):
            uncertain = OutputRowRanges()
            try:
                return self._execute_member_effects(
                    plan,
                    request,
                    cast("_MemberSinkEffectAdapter", sink),
                    ctx,
                    lease,
                    heartbeat,
                    uncertain=uncertain,
                    coordination_token=coordination_token,
                )
            except SinkEffectUnknownError:
                raise
            except BaseException as exc:
                # A later member can lose its connection or its lease. Preserve
                # the earlier answers without reading the store under a lost lease.
                if uncertain:
                    name = request.finalization_members[0].sink_name or request.reservation.sink_node_id
                    write = UncertainWrite(plan.effect_id, name, plan.target, uncertain.describe(whole=False), uncertain.first_reference)
                    note_uncertain_outputs(exc, (write,))
                raise
        attempts = self._effects.get_attempts(effect.effect_id)
        returned_commit = self._returned_attempt(
            attempts,
            action=SinkEffectAttemptAction.COMMIT,
            request_hash=self._commit_request_hash(plan),
        )
        if returned_commit is not None:
            commit_result, commit_attempt = returned_commit
            heartbeat.refresh_and_check(coordination_token=coordination_token)
            result = self._finalize(
                effect_id=effect.effect_id,
                request=request,
                lease=lease,
                heartbeat=heartbeat,
                descriptor=commit_result.descriptor,
                evidence=commit_result.evidence,
                accepted_ordinals=tuple(commit_result.accepted_ordinals),
                diverted_ordinals=tuple(commit_result.diverted_ordinals),
                attempt_id=commit_attempt.attempt_id,
                evidence_kind="returned",
                reconcile_kind=None,
                coordination_token=coordination_token,
            )
            self._fault(SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE)
            return result
        member_ordinals = frozenset(member.ordinal for member in request.finalization_members)
        reconciliation, reconcile_attempt_id, require_first_commit = self._reconcile(
            effect, plan, request, sink, ctx, lease, heartbeat, member_ordinals=member_ordinals, coordination_token=coordination_token
        )
        if reconciliation.kind is SinkEffectReconcileKind.UNKNOWN:
            if not may_replan or not self._needs_new_plan(effect, plan, request, sink):
                raise self._unknown_write(plan, request, attempt_reference(attempts, reconcile_attempt_id))
            heartbeat.refresh_and_check(coordination_token=coordination_token)
            self._effects.reopen_plan(effect.effect_id, lease=lease, coordination_token=coordination_token)
            return None
        if reconciliation.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR:
            assert reconciliation.descriptor is not None
            if plan.descriptor_mode is SinkEffectDescriptorMode.RESULT_DERIVED:
                accepted = reconciliation.accepted_ordinals
                diverted = reconciliation.diverted_ordinals
                if accepted is None or diverted is None:
                    raise LandscapeRecordError("result-derived reconciliation requires an exact accepted/diverted ordinal partition")
                requested = {member.ordinal for member in request.finalization_members}
                if set(accepted) & set(diverted) or set(accepted) | set(diverted) != requested:
                    raise LandscapeRecordError(
                        "result-derived reconciliation ordinal partition must be disjoint and exactly cover requested members"
                    )
                accepted_ordinals = tuple(accepted)
                diverted_ordinals = tuple(diverted)
            else:
                if reconciliation.accepted_ordinals is not None or reconciliation.diverted_ordinals is not None:
                    raise LandscapeRecordError("precomputed reconciliation must not carry result-derived ordinals")
                accepted_ordinals, diverted_ordinals = self._prepared_partition(effect.effect_id, request)
            heartbeat.refresh_and_check(coordination_token=coordination_token)
            result = self._finalize(
                effect_id=effect.effect_id,
                request=request,
                lease=lease,
                heartbeat=heartbeat,
                descriptor=reconciliation.descriptor,
                evidence=reconciliation.evidence,
                accepted_ordinals=accepted_ordinals,
                diverted_ordinals=diverted_ordinals,
                attempt_id=reconcile_attempt_id,
                evidence_kind="reconciled",
                reconcile_kind=reconciliation.kind,
                coordination_token=coordination_token,
            )
            self._fault(SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE)
            return result

        if self._is_restaging_adapter(sink, request.effect_input):
            # Repair a spool-lost staged body from durable inputs before the
            # commit attempt opens; a failed re-derivation is a local
            # precondition failure and must not accrete attempt rows.
            self._guard_external_effect()
            cast("_RestagingSinkEffectAdapter", sink).restage_effect(
                plan,
                cast("SinkEffectPipelineMembersInput", request.effect_input),
                ctx,
            )
            heartbeat.refresh_and_check(coordination_token=coordination_token)
        try:
            commit, commit_attempt_id = self._commit(
                plan,
                sink,
                ctx,
                lease,
                heartbeat,
                member_ordinals=member_ordinals,
                coordination_token=coordination_token,
                sink_name=request.finalization_members[0].sink_name if request.finalization_members else None,
                require_first_commit=require_first_commit,
            )
        except SinkDeliveryAlreadyBegun:
            raise self._unknown_write(plan, request, attempt_reference(attempts, reconcile_attempt_id)) from None
        self._fault(SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE)
        heartbeat.refresh_and_check(coordination_token=coordination_token)
        result = self._finalize(
            effect_id=effect.effect_id,
            request=request,
            lease=lease,
            heartbeat=heartbeat,
            descriptor=commit.descriptor,
            evidence=commit.evidence,
            accepted_ordinals=tuple(commit.accepted_ordinals),
            diverted_ordinals=tuple(commit.diverted_ordinals),
            attempt_id=commit_attempt_id,
            evidence_kind="returned",
            reconcile_kind=None,
            coordination_token=coordination_token,
        )
        self._fault(SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE)
        return result

    def _needs_new_plan(
        self, effect: SinkEffect, plan: SinkEffectPlan, request: SinkEffectExecutionRequest, sink: _SinkEffectAdapter
    ) -> bool:
        if (
            type(request.effect_input) is not SinkEffectPipelineMembersInput
            or not isinstance(sink, ReplanningSinkEffectCapability)
            or self._predecessor_descriptor(effect) is not None
        ):
            return False
        commit_hash = self._commit_request_hash(plan)
        commit_started = any(
            attempt.action is SinkEffectAttemptAction.COMMIT and attempt.request_hash == commit_hash
            for attempt in self._effects.get_attempts(effect.effect_id)
        )
        return sink.effect_needs_new_plan(plan, commit_started=commit_started)

    @staticmethod
    def _is_restaging_adapter(sink: object, effect_input: object) -> bool:
        return type(effect_input) is SinkEffectPipelineMembersInput and isinstance(sink, RestagingSinkEffectCapability)

    @staticmethod
    def _is_member_effect_adapter(sink: object, effect_input: object) -> bool:
        return type(effect_input) is SinkEffectPipelineMembersInput and isinstance(sink, MemberSinkEffectCapability)

    def _execute_member_effects(
        self,
        plan: SinkEffectPlan,
        request: SinkEffectExecutionRequest,
        sink: _MemberSinkEffectAdapter,
        ctx: RestrictedSinkEffectContext,
        lease: SinkEffectLease,
        heartbeat: _SinkEffectLeaseHeartbeat,
        *,
        uncertain: OutputRowRanges,
        coordination_token: CoordinationToken,
    ) -> SinkEffectFinalizationResult:
        if type(request.effect_input) is not SinkEffectPipelineMembersInput:  # pragma: no cover - guarded by caller
            raise TypeError("member effect execution requires pipeline members")
        effect_input = request.effect_input
        last_exact: tuple[SinkEffectCommitResult | SinkEffectReconcileResult, SinkEffectAttempt] | None = None
        # Each ordinal is visited once under this lease. Work done for one
        # member cannot change the recovery history of a later member.
        durable_by_ordinal = {record.ordinal: record for record in self._effects.get_members(plan.effect_id)}
        history_by_ordinal: defaultdict[int, list[SinkEffectAttempt]] = defaultdict(list)
        for attempt in self._effects.get_attempts(plan.effect_id):
            if attempt.member_ordinal is not None:
                history_by_ordinal[attempt.member_ordinal].append(attempt)
        for member in effect_input.members:
            if member.ordinal not in durable_by_ordinal:
                raise LandscapeRecordError(f"sink effect {plan.effect_id} is missing member ordinal {member.ordinal}")
            durable = durable_by_ordinal[member.ordinal]
            if durable.member_state is SinkEffectState.FINALIZED:
                continue
            if durable.prepared_disposition == "diverted":
                # Plan-diverted member: its fate was durably decided when the
                # plan bound (with attribution), so no external commit or
                # reconcile call may ever be attempted for it.
                continue

            returned_commit = self._returned_attempt(
                history_by_ordinal[member.ordinal],
                action=SinkEffectAttemptAction.COMMIT,
                request_hash=self._member_commit_request_hash(plan, member),
                member_ordinal=member.ordinal,
            )
            if returned_commit is not None:
                commit_result, attempt = returned_commit
                self._effects.complete_member_result(attempt.attempt_id, commit_result, lease=lease, coordination_token=coordination_token)
                last_exact = (commit_result, attempt)
                continue

            latest_lost_commit = self._latest_attempt(
                history_by_ordinal[member.ordinal],
                action=SinkEffectAttemptAction.COMMIT,
                state=SinkEffectAttemptState.RESPONSE_LOST,
                member_ordinal=member.ordinal,
            )
            history = history_by_ordinal[member.ordinal]
            # Keep exact evidence across a crash. An unresolved observation
            # needs another check against the same delivery.
            reconcile_hash = self._member_reconcile_request_hash(plan, member)
            had_unknown = bool(history) and any(
                attempt.request_hash == reconcile_hash and reconcile_verdict(attempt) is SinkEffectReconcileKind.UNKNOWN
                for attempt in history
            )
            returned_reconcile = self._returned_attempt(
                [a for a in history if reconcile_verdict(a) is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR]
                if had_unknown
                else history,
                action=SinkEffectAttemptAction.RECONCILE,
                request_hash=reconcile_hash,
                started_after=None if latest_lost_commit is None else latest_lost_commit.started_at,
                member_ordinal=member.ordinal,
            )
            first_only = False
            if returned_reconcile is None:
                check = self._member_check(sink, history, had_unknown=had_unknown)
                reconciliation, reconcile_attempt = self._reconcile_member(
                    plan,
                    member,
                    effect_input,
                    sink,
                    ctx,
                    lease,
                    heartbeat,
                    fresh=check is _MemberCheck.FRESH_RECORD,
                    coordination_token=coordination_token,
                )
                # A missing record could have been deleted after delivery.
                # Keep the member in flight until the fenced first commit.
                first_only = (
                    had_unknown and check is _MemberCheck.CURRENT_RECORD and reconciliation.kind is SinkEffectReconcileKind.NOT_APPLIED
                )
            else:
                reconciliation, reconcile_attempt = returned_reconcile
            if not first_only:
                self._effects.complete_member_result(
                    reconcile_attempt.attempt_id, reconciliation, lease=lease, coordination_token=coordination_token
                )
            if reconciliation.kind is SinkEffectReconcileKind.UNKNOWN:
                uncertain.add(durable.ingest_sequence, reference=attempt_reference(history, reconcile_attempt.attempt_id))
                continue
            if reconciliation.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR:
                last_exact = (reconciliation, reconcile_attempt)
                continue

            try:
                commit_result, commit_attempt = self._commit_member(
                    plan, member, effect_input, sink, ctx, lease, heartbeat, coordination_token=coordination_token, first_only=first_only
                )
            except SinkDeliveryAlreadyBegun:
                uncertain.add(durable.ingest_sequence, reference=attempt_reference(history, reconcile_attempt.attempt_id))
                continue
            self._effects.complete_member_result(
                commit_attempt.attempt_id, commit_result, lease=lease, coordination_token=coordination_token
            )
            last_exact = (commit_result, commit_attempt)

        if uncertain:
            name = request.finalization_members[0].sink_name or request.reservation.sink_node_id
            raise SinkEffectUnknownError(
                (UncertainWrite(plan.effect_id, name, plan.target, uncertain.describe(whole=False), uncertain.first_reference),)
            )
        if any(
            record.member_state is not SinkEffectState.FINALIZED and record.prepared_disposition != "diverted"
            for record in self._effects.get_members(plan.effect_id)
        ):
            raise LandscapeRecordError("sink effect group cannot finalize before every member is exact")
        if last_exact is None:
            last_exact = self._latest_exact_member_result(plan.effect_id)
        result, attempt = last_exact
        self._fault(SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE)
        heartbeat.refresh_and_check(coordination_token=coordination_token)
        # The final group partition comes from the durable per-member
        # dispositions, never from the last member result's group-wide claim:
        # a diverted earlier member would otherwise be finalized as accepted
        # (elspeth-d88f8eee34).
        accepted_ordinals, diverted_ordinals = self._prepared_partition(plan.effect_id, request)
        if isinstance(result, SinkEffectCommitResult):
            finalized = self._finalize(
                effect_id=plan.effect_id,
                request=request,
                lease=lease,
                heartbeat=heartbeat,
                descriptor=result.descriptor,
                evidence=result.evidence,
                accepted_ordinals=accepted_ordinals,
                diverted_ordinals=diverted_ordinals,
                attempt_id=attempt.attempt_id,
                evidence_kind="returned",
                reconcile_kind=None,
                coordination_token=coordination_token,
            )
        else:
            if result.kind is not SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR or result.descriptor is None:
                raise LandscapeRecordError("latest durable member result is not exact")
            finalized = self._finalize(
                effect_id=plan.effect_id,
                request=request,
                lease=lease,
                heartbeat=heartbeat,
                descriptor=result.descriptor,
                evidence=result.evidence,
                accepted_ordinals=accepted_ordinals,
                diverted_ordinals=diverted_ordinals,
                attempt_id=attempt.attempt_id,
                evidence_kind="reconciled",
                reconcile_kind=result.kind,
                coordination_token=coordination_token,
            )
        self._fault(SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE)
        return finalized

    @contextmanager
    def _member_dispatch(
        self,
        attempt: SinkEffectAttempt,
        ctx: RestrictedSinkEffectContext,
        heartbeat: _SinkEffectLeaseHeartbeat,
        *,
        coordination_token: CoordinationToken,
        keeps_error_answers: bool = False,
    ) -> Iterator[tuple[RestrictedSinkEffectContext, LimiterWaitClock, MemberCallMeasurements]]:
        """Scope the member's authority and keep local admission out of its call duration.

        ``keeps_error_answers`` is for a write whose adapter can say what its error answers prove.
        Such a write also keeps its client's report that nothing was sent.
        """
        revoke: Callable[[], None] | None = None
        refusals = (InvalidHTTPHeaderValue, LimiterWaitExceeded, LimiterWaitInterrupted)
        with (
            exclude_limiter_waits() as waits,
            member_call_timing() as measurements,
            cancel_limiter_waits_on(heartbeat.failure_event),
            uncapped_calls(latch=self._check_wait_interruptions),
        ):
            try:
                attempt_ctx, revoke = self._member_attempt_context(attempt, ctx, heartbeat, coordination_token=coordination_token)
                yield attempt_ctx, waits, measurements
            except BaseException as exc:
                if (
                    isinstance(exc, refusals) or (isinstance(exc, contract_errors.PermitWaitLoss) and waits.needs_shutdown_drain())
                ) and only_throttled(measurements.total.statuses):
                    refusal = SinkEffectAttemptRefusal(attempt.attempt_id, exc, measurements.total)
                    self._record_returned(attempt, refusal, None, coordination_token=coordination_token)
                    raise
                cause = SinkEffectResponseLostCause.UNRECORDED
                if keeps_error_answers and measurements.total.nothing_was_sent:
                    cause = SinkEffectResponseLostCause.NOT_SENT
                elif keeps_error_answers and are_error_answers(measurements.total.statuses):
                    cause = SinkEffectResponseLostCause.ERROR_ANSWERS
                self._effects.mark_response_lost(
                    attempt.attempt_id,
                    coordination_token=coordination_token,
                    cause=cause,
                    member_timing=measurements.total,
                )
                raise
            finally:
                if revoke is not None:
                    revoke()

    @staticmethod
    def _member_check(sink: object, history: Sequence[SinkEffectAttempt], *, had_unknown: bool) -> _MemberCheck:
        """Only use a fresh lookup if every write demonstrably applied nothing."""
        if not isinstance(sink, FreshMemberReconcileCapability):
            return _MemberCheck.DELIVERY_STATUS
        if had_unknown:
            return _MemberCheck.CURRENT_RECORD
        answers = [error_answers(attempt) for attempt in history if attempt.action is SinkEffectAttemptAction.COMMIT]
        if all(statuses is not None and (not statuses or sink.write_was_refused(statuses)) for statuses in answers):
            return _MemberCheck.FRESH_RECORD
        return _MemberCheck.CURRENT_RECORD

    def _reconcile_member(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        sink: _MemberSinkEffectAdapter,
        ctx: RestrictedSinkEffectContext,
        lease: SinkEffectLease,
        heartbeat: _SinkEffectLeaseHeartbeat,
        *,
        fresh: bool,
        coordination_token: CoordinationToken,
    ) -> tuple[SinkEffectReconcileResult, SinkEffectAttempt]:
        self._guard_external_effect()
        attempt = self._effects.begin_attempt(
            SinkEffectAttemptRequest(
                effect_id=plan.effect_id,
                member_ordinal=member.ordinal,
                generation=lease.generation,
                action=SinkEffectAttemptAction.RECONCILE,
                call_kind=sink.effect_call_type,
                request_hash=self._member_reconcile_request_hash(plan, member),
            ),
            coordination_token=coordination_token,
        )
        self._guard_external_effect()
        started = time.monotonic()
        with self._member_dispatch(attempt, ctx, heartbeat, coordination_token=coordination_token) as (attempt_ctx, waits, measurements):
            if fresh and isinstance(sink, FreshMemberReconcileCapability):
                # No attempt of this run can have been applied, so a record that differs is not this run's doing.
                result = sink.reconcile_fresh_member_effect(plan, member, effect_input, attempt_ctx)
            else:
                result = sink.reconcile_member_effect(plan, member, effect_input, attempt_ctx)
        latency_ms = (waits.monotonic() - started) * 1_000
        attempt_result = self._build_returned_record(
            attempt.attempt_id,
            lambda: SinkEffectAttemptResult(
                attempt_id=attempt.attempt_id,
                evidence=encode_sink_effect_returned_result(result),
                latency_ms=latency_ms,
                member_scoped=True,
                member_timing=measurements.total,
            ),
            coordination_token=coordination_token,
            member_timing=measurements.total,
        )
        recorded = self._record_returned(attempt, attempt_result, heartbeat, coordination_token=coordination_token)
        return result, recorded

    def _commit_member(
        self,
        plan: SinkEffectPlan,
        member: SinkEffectMember,
        effect_input: SinkEffectPipelineMembersInput,
        sink: _MemberSinkEffectAdapter,
        ctx: RestrictedSinkEffectContext,
        lease: SinkEffectLease,
        heartbeat: _SinkEffectLeaseHeartbeat,
        *,
        coordination_token: CoordinationToken,
        first_only: bool,
    ) -> tuple[SinkEffectCommitResult, SinkEffectAttempt]:
        self._guard_external_effect()
        attempt = self._effects.begin_attempt(
            SinkEffectAttemptRequest(
                effect_id=plan.effect_id,
                member_ordinal=member.ordinal,
                generation=lease.generation,
                action=SinkEffectAttemptAction.COMMIT,
                call_kind=sink.effect_call_type,
                request_hash=self._member_commit_request_hash(plan, member),
                require_first_commit=first_only,
            ),
            coordination_token=coordination_token,
        )
        self._fault(SinkEffectExecutionSeam.BEFORE_EFFECT)
        self._guard_external_effect()
        started = time.monotonic()
        with self._member_dispatch(
            attempt,
            ctx,
            heartbeat,
            coordination_token=coordination_token,
            keeps_error_answers=isinstance(sink, FreshMemberReconcileCapability),
        ) as (attempt_ctx, waits, measurements):
            result = sink.commit_member_effect(plan, member, effect_input, attempt_ctx)
            refusal = result.member_limiter_refusal(member.ordinal) if type(result) is SinkEffectCommitResult else None
            self._fault(SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN)
        latency_ms = (waits.monotonic() - started) * 1_000
        attempt_result = self._build_returned_record(
            attempt.attempt_id,
            lambda: SinkEffectAttemptResult(
                attempt_id=attempt.attempt_id,
                evidence=encode_sink_effect_returned_result(result),
                latency_ms=latency_ms,
                member_scoped=True,
                member_timing=measurements.total,
            ),
            coordination_token=coordination_token,
            member_timing=measurements.total,
            limiter_refusal=refusal,
        )
        recorded = self._record_returned(attempt, attempt_result, heartbeat, coordination_token=coordination_token)
        return result, recorded

    def _latest_exact_member_result(
        self,
        effect_id: str,
    ) -> tuple[SinkEffectCommitResult | SinkEffectReconcileResult, SinkEffectAttempt]:
        for attempt in reversed(self._effects.get_attempts(effect_id)):
            if (
                attempt.member_ordinal is None
                or attempt.state is not SinkEffectAttemptState.RETURNED
                or attempt.action not in {SinkEffectAttemptAction.COMMIT, SinkEffectAttemptAction.RECONCILE}
                or attempt.evidence_json is None
            ):
                continue
            result = decode_sink_effect_returned_result(attempt.action, attempt.evidence_json)
            if isinstance(result, SinkEffectCommitResult) or (
                isinstance(result, SinkEffectReconcileResult) and result.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
            ):
                return result, attempt
        raise LandscapeRecordError("finalized member set is missing an exact returned attempt")

    @staticmethod
    def _member_reconcile_request_hash(plan: SinkEffectPlan, member: SinkEffectMember) -> str:
        return stable_hash(
            {
                "effect_id": plan.effect_id,
                "member_effect_id": member.member_effect_id,
                "member_ordinal": member.ordinal,
                "plan_hash": plan.plan_hash,
                "schema": "sink-member-effect-reconcile-request-v1",
            }
        )

    @staticmethod
    def _member_commit_request_hash(plan: SinkEffectPlan, member: SinkEffectMember) -> str:
        return stable_hash(
            {
                "effect_id": plan.effect_id,
                "member_effect_id": member.member_effect_id,
                "member_ordinal": member.ordinal,
                "plan_hash": plan.plan_hash,
                "schema": "sink-member-effect-commit-request-v1",
            }
        )

    def _request_for_effect(
        self,
        effect: SinkEffect,
        request: SinkEffectExecutionRequest,
        include_paths: bool,
    ) -> SinkEffectExecutionRequest:
        if type(request.effect_input) is not SinkEffectPipelineMembersInput:
            return request
        durable_members = self._effects.get_members(effect.effect_id)
        caller_by_token = {member.token_id: member for member in request.effect_input.members}
        finalization_by_token = {
            member.token_id: finalization
            for member, finalization in zip(request.effect_input.members, request.finalization_members, strict=True)
        }
        current_members: list[SinkEffectMember] = []
        current_finalization: list[SinkEffectFinalizationMember] = []
        for durable in durable_members:
            if durable.token_id not in caller_by_token or durable.token_id not in finalization_by_token:
                raise LandscapeRecordError(f"open sink effect {effect.effect_id} cannot be recovered from a partial caller partition")
            caller = caller_by_token[durable.token_id]
            finalization = finalization_by_token[durable.token_id]
            current_members.append(
                replace(
                    caller,
                    ordinal=durable.ordinal,
                    member_effect_id=durable.member_effect_id,
                    terminal_path=finalization.path if include_paths else None,
                )
            )
            # The durable ordinal is authoritative and differs whenever a batch
            # spans several effects (each restarts at zero): rebind it then. An
            # equal ordinal would only re-run the constructor on the same values.
            current_finalization.append(
                finalization if finalization.ordinal == durable.ordinal else replace(finalization, ordinal=durable.ordinal)
            )
        members = tuple(current_members)
        if any(member.routing_context is not None for member in members):
            if any(member.routing_context is None for member in members):
                raise LandscapeRecordError("sink routing context is incomplete for the current effect")
            if compute_pipeline_membership_hash(members) != effect.membership_or_manifest_hash:
                raise LandscapeRecordError("sink routing context does not bind the current effect membership")
        snapshot, delivered_count = self._target_snapshot_members(
            effect,
            members,
            known_members=caller_by_token,
        )
        return SinkEffectExecutionRequest(
            reservation=request.reservation,
            effect_input=SinkEffectPipelineMembersInput(
                members=members,
                target_snapshot_members=snapshot,
                target_delivered_member_count=delivered_count,
            ),
            finalization_members=tuple(current_finalization),
        )

    def _target_snapshot_members(
        self,
        effect: SinkEffect,
        current_members: tuple[SinkEffectMember, ...],
        *,
        known_members: Mapping[str, SinkEffectMember],
    ) -> tuple[tuple[SinkEffectMember, ...], int]:
        chain: list[SinkEffect] = []
        predecessor_id = effect.predecessor_effect_id
        # The walk ends at the stream's first effect or at a repeated effect.
        # Its length is not limited: every resume and every late drain of
        # another worker's rows legally adds an effect to the stream, so a
        # count would stop a valid run. A repeat is the only real fault.
        seen = {effect.effect_id}
        while predecessor_id is not None:
            if predecessor_id in seen:
                raise LandscapeRecordError("sink effect predecessor chain is cyclic")
            seen.add(predecessor_id)
            predecessor = self._require_effect(predecessor_id)
            if predecessor.state is not SinkEffectState.FINALIZED:
                raise SinkEffectPredecessorPending(f"sink effect {effect.effect_id} is waiting for predecessor {predecessor.effect_id}")
            chain.append(predecessor)
            predecessor_id = predecessor.predecessor_effect_id
        chain.reverse()

        snapshot: list[SinkEffectMember] = []
        # Delivery counts every chain member BEFORE the disposition filter:
        # a diverted member reached this output even though it never reached
        # the target, and dropping it from the count is exactly what made an
        # all-diverted predecessor indistinguishable from a fresh run
        # (elspeth-694f771c69). Predecessors are all FINALIZED — the walk
        # above raises SinkEffectPredecessorPending otherwise — so the count
        # is complete for the stream, whichever workers prepared it.
        delivered_count = len(current_members)
        include_routing_context = any(member.routing_context is not None for member in current_members)
        include_error_reason = any(
            member.routing_context is not None and member.routing_context.error_reason is not None for member in current_members
        )
        include_disposition_reason = any(
            member.routing_context is not None and member.routing_context.disposition_reason is not None for member in current_members
        )
        need_paths = bool(current_members and current_members[0].terminal_path is not None)
        recent = dict(self._effects.recent_uniform_paths) if need_paths else {}
        for predecessor in chain:
            durable_members = self._effects.get_members(predecessor.effect_id)
            paths = {}
            if need_paths and predecessor.effect_id not in recent:
                accepted = {m.token_id for m in durable_members if m.prepared_disposition == "accepted"}
                paths = self._completed_outcomes(predecessor, accepted)
                routes = {outcome.path for outcome in paths.values()}
                if len(routes) == 1:
                    self._effects.recent_uniform_paths.append((predecessor.effect_id, routes.pop()))
            restored = (
                {
                    member.token_id: member
                    for member in self._restore_routing_context_members(
                        predecessor,
                        durable_members,
                        include_error_reason=include_error_reason,
                        include_disposition_reason=include_disposition_reason,
                    )
                }
                if include_routing_context
                else {}
            )
            for durable in durable_members:
                delivered_count += 1
                # Diverted members never reached the target: replaying them in
                # a cumulative successor would republish rejected rows as if
                # they were immutable predecessor content.
                if durable.prepared_disposition == "diverted":
                    continue
                if durable.prepared_disposition != "accepted":
                    raise LandscapeRecordError(
                        f"finalized sink effect predecessor {predecessor.effect_id} member ordinal "
                        f"{durable.ordinal} is missing its accepted/diverted disposition"
                    )
                if include_routing_context:
                    member = restored[durable.token_id]
                elif durable.token_id in known_members:
                    known = known_members[durable.token_id]
                    member = replace(known, member_effect_id=durable.member_effect_id)
                else:
                    member = self._hydrate_member(durable)
                path = paths[durable.token_id].path if paths else member.terminal_path
                if predecessor.effect_id in recent:
                    path = recent[predecessor.effect_id]
                snapshot.append(replace(member, ordinal=len(snapshot), terminal_path=path))
        current_start = len(snapshot)
        snapshot.extend(replace(member, ordinal=current_start + ordinal) for ordinal, member in enumerate(current_members))
        return tuple(snapshot), delivered_count

    def _restore_routing_context_members(
        self,
        effect: SinkEffect,
        durable_members: tuple[SinkEffectMemberRecord, ...],
        *,
        include_error_reason: bool = False,
        include_disposition_reason: bool = False,
    ) -> tuple[SinkEffectMember, ...]:
        """Prove complete, all-accepted predecessor context from terminal evidence."""
        if effect.state is not SinkEffectState.FINALIZED or not durable_members:
            raise LandscapeRecordError("sink routing context requires a finalized nonempty predecessor")
        token_ids = {member.token_id for member in durable_members}
        if len(token_ids) != len(durable_members) or [member.ordinal for member in durable_members] != list(range(len(durable_members))):
            raise LandscapeRecordError("sink routing context predecessor membership is not dense and unique")
        completed = self._completed_outcomes(effect, token_ids)
        restored: list[SinkEffectMember] = []
        primary_members: dict[str, defaultdict[str, list[SinkEffectMemberRecord]]] = {}
        for durable in durable_members:
            if (
                durable.effect_id != effect.effect_id
                or durable.run_id != effect.run_id
                or durable.sink_node_id != effect.sink_node_id
                or durable.role is not effect.role
                or durable.member_state is not SinkEffectState.FINALIZED
                or durable.prepared_disposition != "accepted"
            ):
                raise LandscapeRecordError("sink routing context requires exact all-accepted predecessor membership")
            terminal = completed[durable.token_id]
            if terminal.outcome is None:
                raise LandscapeRecordError("sink routing context is missing its completed outcome")
            if effect.role is SinkEffectRole.FAILSINK:
                if (terminal.outcome, terminal.path) != (TerminalOutcome.TRANSIENT, TerminalPath.SINK_FALLBACK_TO_FAILSINK):
                    raise LandscapeRecordError("sink routing context failsink disposition is divergent")
                if durable.primary_effect_id is None:
                    raise LandscapeRecordError("sink routing context is missing its primary linkage")
                if durable.primary_effect_id not in primary_members:
                    primary = self._effects.get_effect(durable.primary_effect_id)
                    if (
                        primary is None
                        or primary.effect_id != durable.primary_effect_id
                        or primary.run_id != effect.run_id
                        or primary.role is not SinkEffectRole.PRIMARY
                        or primary.state is not SinkEffectState.FINALIZED
                    ):
                        raise LandscapeRecordError("sink routing context primary effect is divergent")
                    by_token: defaultdict[str, list[SinkEffectMemberRecord]] = defaultdict(list)
                    for member in self._effects.get_members(primary.effect_id):
                        by_token[member.token_id].append(member)
                    primary_members[primary.effect_id] = by_token
                linked = primary_members[durable.primary_effect_id][durable.token_id]
                if (
                    len(linked) != 1
                    or linked[0].row_id != durable.row_id
                    or linked[0].prepared_disposition != "diverted"
                    or linked[0].member_state is not SinkEffectState.FINALIZED
                ):
                    raise LandscapeRecordError("sink routing context lacks its exact diverted primary member")
            error_reason = None
            if include_error_reason:
                from elspeth.engine.executors.sink_error_reason import resolve_sink_error_reason

                error_reason = resolve_sink_error_reason(
                    self._factory,
                    run_id=effect.run_id,
                    token_id=durable.token_id,
                    row_id=durable.row_id,
                    sink_node_id=effect.sink_node_id,
                    sink_name=None,
                    outcome=terminal.outcome,
                    path=terminal.path,
                    error_hash=terminal.error_hash,
                )
            disposition_reason = None
            hydrated = None
            if include_disposition_reason:
                from elspeth.engine.executors.sink_disposition_reason import resolve_sink_disposition_reason

                hydrated = self._hydrate_member(durable)
                disposition_reason = resolve_sink_disposition_reason(
                    self._factory,
                    run_id=effect.run_id,
                    token_id=durable.token_id,
                    row_id=durable.row_id,
                    sink_node_id=effect.sink_node_id,
                    sink_name=None,
                    outcome=terminal.outcome,
                    path=terminal.path,
                    error_hash=terminal.error_hash,
                    row=hydrated.row,
                )
            try:
                routing = SinkEffectRoutingContext(
                    outcome=terminal.outcome,
                    path=terminal.path,
                    error_hash=terminal.error_hash,
                    primary_effect_id=durable.primary_effect_id,
                    error_reason=error_reason,
                    disposition_reason=disposition_reason,
                )
            except (TypeError, ValueError) as exc:
                raise LandscapeRecordError("sink routing context completed evidence is invalid") from exc
            if hydrated is None:
                restored.append(self._hydrate_member(durable, routing_context=routing))
            else:
                restored.append(replace(hydrated, pending_identity_hash=routing.identity_hash, routing_context=routing))
        members = tuple(restored)
        if compute_pipeline_membership_hash(members) != effect.membership_or_manifest_hash:
            raise LandscapeRecordError("sink routing context does not bind the original effect membership")
        return members

    def _completed_outcomes(self, effect: SinkEffect, token_ids: set[str]) -> dict[str, TokenOutcome]:
        completed: dict[str, TokenOutcome] = {}
        for outcome in self._factory.query.get_token_outcomes_for_tokens(effect.run_id, tuple(token_ids)):
            if outcome.run_id != effect.run_id or outcome.token_id not in token_ids:
                raise LandscapeRecordError("sink routing context outcome has foreign ownership")
            if outcome.completed:
                if outcome.token_id in completed:
                    raise LandscapeRecordError("sink routing context has ambiguous completed outcomes")
                completed[outcome.token_id] = outcome
        if completed.keys() != token_ids:
            raise LandscapeRecordError("sink routing context is missing its completed outcome")
        return completed

    def _persist_pipeline_member_payloads(self, effect_input: object) -> None:
        if type(effect_input) is not SinkEffectPipelineMembersInput:
            return
        store = self._factory.payload_store
        if store is None:
            return
        if isinstance(store, RunPayloadStore):
            # Reservation distinguishes existing members from new ones before
            # accepting bytes. A retry must preserve an existing member's seal.
            self._guard_external_effect()
            return
        for member in effect_input.members:
            content = canonical_json(deep_thaw(member.row)).encode("utf-8")
            self._guard_external_effect()
            content_hash = store.store(content)
            if content_hash != member.payload_hash:
                raise LandscapeRecordError("sink effect payload store returned a divergent member content hash")

    def _hydrate_member(
        self, durable: SinkEffectMemberRecord, *, routing_context: SinkEffectRoutingContext | None = None
    ) -> SinkEffectMember:
        store = self._factory.payload_store
        if store is None:
            raise LandscapeRecordError("replacing sink effect recovery requires the configured payload store")
        self._guard_external_effect()
        if isinstance(store, RunPayloadStore):
            hold_sink_member(store, durable)
        content = store.retrieve(durable.payload_hash)
        try:
            row = canonical_json_loads(content)
        except (TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LandscapeRecordError("sink effect member payload is not canonical JSON") from exc
        if type(row) is not dict or canonical_json(row).encode("utf-8") != content:
            raise LandscapeRecordError("sink effect member payload is not an exact canonical object")
        return SinkEffectMember(
            ordinal=durable.ordinal,
            token_id=durable.token_id,
            row_id=durable.row_id,
            ingest_sequence=durable.ingest_sequence,
            lineage_json=durable.lineage_json,
            lineage_hash=durable.lineage_hash,
            payload_hash=durable.payload_hash,
            row=row,
            member_effect_id=durable.member_effect_id,
            primary_effect_id=durable.primary_effect_id,
            pending_identity_hash=routing_context.identity_hash if routing_context is not None else stable_hash({}),
            routing_context=routing_context,
        )

    def _prepare(
        self,
        effect: SinkEffect,
        request: SinkEffectExecutionRequest,
        sink: _SinkEffectAdapter,
        ctx: RestrictedSinkEffectContext,
        *,
        coordination_token: CoordinationToken,
    ) -> SinkEffectPlan:
        if effect.state is not SinkEffectState.RESERVED:
            return self._load_plan(effect)
        # Preparation runs side-effecting adapter code, so ownership must be
        # durably claimed before any staging mutation. Whether another
        # worker's claim is still live is the repository's decision against
        # Landscape database time (ADR-047), never this process clock's: the
        # claim is attempted and a live foreign claim comes back as the typed
        # refusal that the lease wait understands. Abandoned inspect intents
        # are closed while their generation still matches the row; the claim
        # then bumps the generation and fences the eventual plan bind.
        self._close_abandoned_attempts(effect.effect_id, actions=(SinkEffectAttemptAction.INSPECT,), coordination_token=coordination_token)
        claim_started = time.monotonic()
        try:
            claim = self._effects.claim_preparation(
                effect.effect_id,
                owner=self._worker_id,
                ttl=self._lease_ttl,
                coordination_token=coordination_token,
            )
        except SinkEffectLeaseLiveError as exc:
            raise SinkEffectLeaseHeld(f"sink effect {effect.effect_id} preparation is claimed by another worker") from exc
        except LandscapeRecordError as exc:
            current = self._require_effect(effect.effect_id)
            if current.state in {SinkEffectState.PREPARED, SinkEffectState.IN_FLIGHT, SinkEffectState.FINALIZED}:
                return self._load_plan(current)
            if self._held_lease_remaining_seconds(current) is not None:
                raise SinkEffectLeaseHeld(f"sink effect {effect.effect_id} preparation advanced concurrently under another worker") from exc
            raise
        self._fault(SinkEffectExecutionSeam.AFTER_PREPARATION_CLAIM)
        effect = self._require_effect(effect.effect_id)
        if effect.state is not SinkEffectState.RESERVED:  # pragma: no cover - claim holds the effect reserved
            return self._load_plan(effect)
        heartbeat = _SinkEffectLeaseHeartbeat(
            effects=self._effects,
            claim=claim,
            claim_started=claim_started,
            ttl=self._lease_ttl,
            coordination_token=coordination_token,
            shutdown_event=self._shutdown_event,
            check_wait_interruptions=self._check_wait_interruptions,
        )
        heartbeat.start()
        try:
            predecessor = self._predecessor_descriptor(effect)
            inspection_request = SinkEffectInspectionRequest(
                effect_id=effect.effect_id,
                target=effect.target_json,
                predecessor_descriptor=predecessor,
                input_kind=request.reservation.input_kind,
            )
            request_hash = stable_hash(
                {
                    "effect_id": effect.effect_id,
                    "predecessor": None if predecessor is None else predecessor.content_hash,
                    "schema": "sink-effect-inspection-request-v1",
                    "target": effect.target_json,
                }
            )
            # Every pipeline preparation claim needs its own inspection, including after reopen_plan.
            returned_inspection = None
            if effect.input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT:
                returned_inspection = self._returned_attempt(
                    self._effects.get_attempts(effect.effect_id), action=SinkEffectAttemptAction.INSPECT, request_hash=request_hash
                )
            if returned_inspection is not None:
                inspection, _attempt = returned_inspection
            else:
                self._guard_external_effect()
                inspection_attempt = self._effects.begin_attempt(
                    SinkEffectAttemptRequest(
                        effect_id=effect.effect_id,
                        member_ordinal=None,
                        generation=effect.generation,
                        action=SinkEffectAttemptAction.INSPECT,
                        call_kind=sink.effect_call_type,
                        request_hash=request_hash,
                        local_inspection=sink.effect_call_type is CallType.HTTP
                        and self._is_member_effect_adapter(sink, request.effect_input),
                    ),
                    coordination_token=coordination_token,
                )
                self._guard_external_effect()
                started = time.monotonic()
                try:
                    inspection = sink.inspect_effect(inspection_request, ctx)
                except BaseException:
                    self._effects.mark_response_lost(inspection_attempt.attempt_id, coordination_token=coordination_token)
                    raise
                latency_ms = (time.monotonic() - started) * 1_000
                attempt_result = self._build_returned_record(
                    inspection_attempt.attempt_id,
                    lambda: SinkEffectAttemptResult(
                        attempt_id=inspection_attempt.attempt_id,
                        evidence=encode_sink_effect_returned_result(inspection),
                        latency_ms=latency_ms,
                        member_scoped=False,
                    ),
                    coordination_token=coordination_token,
                )
                self._record_returned(
                    inspection_attempt,
                    attempt_result,
                    None,
                    coordination_token=coordination_token,
                    input_kind=request.reservation.input_kind,
                )
            self._fault(SinkEffectExecutionSeam.AFTER_INSPECTION)
            heartbeat.refresh_and_check(coordination_token=coordination_token)
            first_publication = None
            if (
                isinstance(sink, FirstPublicationCapability)
                and sink.needs_first_publication
                and type(request.effect_input) is SinkEffectPipelineMembersInput
            ):
                snapshot = request.effect_input.target_snapshot_members
                has_history = len(snapshot) > len(request.effect_input.members)
                if has_history != (predecessor is not None):
                    raise LandscapeRecordError("accepted sink history and published predecessor disagree")
                if has_history:
                    first_publication = self._effects.first_publication(effect, snapshot[0])
            prepare_request = SinkEffectPrepareRequest(
                effect_id=effect.effect_id,
                effect_input=request.effect_input,
                inspection=inspection,
                first_publication=first_publication,
            )
            self._guard_external_effect()
            plan = sink.prepare_effect(prepare_request, ctx)
            prepare_request.validate_plan(plan)
        finally:
            heartbeat.stop_at_the_end_of_its_work()
        heartbeat.refresh_and_check(coordination_token=coordination_token)
        self._guard_export_result(request.reservation.input_kind)
        self._effects.complete_plan(effect.effect_id, plan, claim=claim, coordination_token=coordination_token)
        self._fault(SinkEffectExecutionSeam.AFTER_PLAN_CAS)
        return plan

    @staticmethod
    def _load_plan(effect: SinkEffect) -> SinkEffectPlan:
        return decode_sink_effect_plan(effect.plan_json)

    @staticmethod
    def _require_plan_members(plan: SinkEffectPlan, member_count: int) -> None:
        """Hold a durable plan's member lists to the check its writer made."""
        try:
            plan.require_member_count(member_count)
        except ValueError as exc:
            raise LandscapeRecordError("durable sink effect plan does not name exactly the effect's members") from exc

    def _lease(self, effect: SinkEffect, *, coordination_token: CoordinationToken) -> SinkEffectLease:
        try:
            if effect.state is SinkEffectState.PREPARED:
                return self._effects.acquire_lease(
                    effect.effect_id,
                    owner=self._worker_id,
                    ttl=self._lease_ttl,
                    coordination_token=coordination_token,
                )
            if effect.state is not SinkEffectState.IN_FLIGHT or effect.lease_expires_at is None:
                raise LandscapeRecordError(f"sink effect cannot execute from state {effect.state.value!r}")
            # Whether this worker's own lease is still live, or a foreign
            # lease has expired, is decided by the repository against
            # Landscape database time (ADR-047): acquire_lease re-acquires a
            # live own lease idempotently, takeover_expired refuses a live
            # foreign lease with the typed error mapped to the lease wait.
            if effect.lease_owner == self._worker_id:
                try:
                    return self._effects.acquire_lease(
                        effect.effect_id,
                        owner=self._worker_id,
                        ttl=self._lease_ttl,
                        coordination_token=coordination_token,
                    )
                except LandscapeRecordError:
                    return self._effects.takeover_expired(
                        effect.effect_id,
                        owner=self._worker_id,
                        ttl=self._lease_ttl,
                        coordination_token=coordination_token,
                    )
            try:
                return self._effects.takeover_expired(
                    effect.effect_id,
                    owner=self._worker_id,
                    ttl=self._lease_ttl,
                    coordination_token=coordination_token,
                )
            except SinkEffectLeaseLiveError as exc:
                raise SinkEffectLeaseHeld(f"sink effect {effect.effect_id} has a live lease owned by another worker") from exc
        except SinkEffectLeaseHeld:
            raise
        except LandscapeRecordError as exc:
            current = self._require_effect(effect.effect_id)
            if current.state is SinkEffectState.FINALIZED or self._held_lease_remaining_seconds(current) is not None:
                raise SinkEffectLeaseHeld(
                    f"sink effect {effect.effect_id} execution authority advanced concurrently under another worker"
                ) from exc
            raise

    def _reconcile(
        self,
        effect: SinkEffect,
        plan: SinkEffectPlan,
        request: SinkEffectExecutionRequest,
        sink: _SinkEffectAdapter,
        ctx: RestrictedSinkEffectContext,
        lease: SinkEffectLease,
        heartbeat: _SinkEffectLeaseHeartbeat,
        *,
        member_ordinals: frozenset[int],
        coordination_token: CoordinationToken,
    ) -> tuple[SinkEffectReconcileResult, str, bool]:
        request_hash = self._reconcile_request_hash(plan)
        attempts = self._effects.get_attempts(plan.effect_id)
        latest_lost_commit = self._latest_attempt(
            attempts,
            action=SinkEffectAttemptAction.COMMIT,
            state=SinkEffectAttemptState.RESPONSE_LOST,
        )
        # Recheck undecided pipeline writes. Audit exports keep their own
        # recovery policy. A contradiction belongs only to its exact plan.
        verdicts = [(a, reconcile_verdict(a)) for a in attempts if a.request_hash == request_hash]
        had_unknown = any(verdict is SinkEffectReconcileKind.UNKNOWN for _, verdict in verdicts)
        standing = {SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR}
        if plan.input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT:
            standing.add(SinkEffectReconcileKind.UNKNOWN)
        returned = self._returned_attempt(
            [attempt for attempt, verdict in verdicts if verdict in standing],
            action=SinkEffectAttemptAction.RECONCILE,
            request_hash=request_hash,
            started_after=None if latest_lost_commit is None else latest_lost_commit.started_at,
        )
        if returned is not None:
            result, attempt = returned
            return result, attempt.attempt_id, False
        self._guard_external_effect()
        attempt = self._effects.begin_attempt(
            SinkEffectAttemptRequest(
                effect_id=plan.effect_id,
                member_ordinal=None,
                generation=lease.generation,
                action=SinkEffectAttemptAction.RECONCILE,
                call_kind=sink.effect_call_type,
                request_hash=request_hash,
            ),
            coordination_token=coordination_token,
        )
        self._guard_external_effect()
        started = time.monotonic()
        try:
            result = sink.reconcile_effect(plan, ctx)
        except BaseException:
            self._effects.mark_response_lost(attempt.attempt_id, coordination_token=coordination_token)
            raise
        latency_ms = (time.monotonic() - started) * 1_000

        def build() -> SinkEffectAttemptResult:
            if plan.descriptor_mode is not SinkEffectDescriptorMode.RESULT_DERIVED and result.accepted_ordinals is not None:
                raise LandscapeRecordError("precomputed reconciliation must not carry result-derived ordinals")
            return SinkEffectAttemptResult(
                attempt_id=attempt.attempt_id,
                evidence=encode_sink_effect_returned_result(result),
                latency_ms=latency_ms,
                member_scoped=False,
                effect_member_ordinals=member_ordinals,
            )

        attempt_result = self._build_returned_record(attempt.attempt_id, build, coordination_token=coordination_token)
        self._record_returned(attempt, attempt_result, heartbeat, coordination_token=coordination_token, input_kind=plan.input_kind)
        # In particular an empty, recreated database ledger cannot prove
        # that a write never happened. Only begin_attempt can rule one out.
        if had_unknown and result.kind is SinkEffectReconcileKind.NOT_APPLIED and not self._needs_new_plan(effect, plan, request, sink):
            if any(a.action is SinkEffectAttemptAction.COMMIT for a in attempts):
                raise self._unknown_write(plan, request, attempt_reference(attempts, attempt.attempt_id))
            return result, attempt.attempt_id, True
        return result, attempt.attempt_id, False

    def _commit(
        self,
        plan: SinkEffectPlan,
        sink: _SinkEffectAdapter,
        ctx: RestrictedSinkEffectContext,
        lease: SinkEffectLease,
        heartbeat: _SinkEffectLeaseHeartbeat,
        *,
        member_ordinals: frozenset[int],
        coordination_token: CoordinationToken,
        sink_name: str | None,
        require_first_commit: bool,
    ) -> tuple[SinkEffectCommitResult, str]:
        request_hash = self._commit_request_hash(plan)
        self._guard_external_effect()
        attempt = self._effects.begin_attempt(
            SinkEffectAttemptRequest(
                effect_id=plan.effect_id,
                member_ordinal=None,
                generation=lease.generation,
                action=SinkEffectAttemptAction.COMMIT,
                call_kind=sink.effect_call_type,
                request_hash=request_hash,
                require_first_commit=require_first_commit,
            ),
            coordination_token=coordination_token,
        )
        self._fault(SinkEffectExecutionSeam.BEFORE_EFFECT)
        self._guard_external_effect()

        next_warning: float | None = None
        stop_deadline: float | None = None
        next_authority_check: float | None = None

        def check_wait(acquired: bool) -> None:
            nonlocal next_warning, stop_deadline, next_authority_check
            heartbeat.check_and_raise()
            if acquired:
                self._guard_external_effect()
                heartbeat.refresh_and_check(coordination_token=coordination_token)
                self._guard_external_effect()
                return
            now = self._clock.monotonic()
            # The check writes to the session store in a Web run, and the lock is polled every 10 ms.
            if next_authority_check is None or now >= next_authority_check:
                self._guard_external_effect()
                next_authority_check = now + 1.0
            if stop_deadline is None:
                stop_deadline = now + _FILE_LOCK_GRACE_SECONDS if shutdown_requested(self._shutdown_event) else None
            elif now >= stop_deadline:
                self._check_wait_interruptions()
            if next_warning is None:
                next_warning = now + 5
            elif now >= next_warning:
                logger.warning("Output '%s' is waiting for its local file lock.", sink_name or ctx.sink_node_id)
                next_warning = now + 60

        started = time.monotonic()
        try:
            with guard_publication_wait(check_wait):
                result = sink.commit_effect(plan, ctx)
            self._fault(SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN)
        except BaseException:
            self._effects.mark_response_lost(attempt.attempt_id, coordination_token=coordination_token)
            raise
        latency_ms = (time.monotonic() - started) * 1_000
        attempt_result = self._build_returned_record(
            attempt.attempt_id,
            lambda: SinkEffectAttemptResult(
                attempt_id=attempt.attempt_id,
                evidence=encode_sink_effect_returned_result(result),
                latency_ms=latency_ms,
                member_scoped=False,
                effect_member_ordinals=member_ordinals,
            ),
            coordination_token=coordination_token,
        )
        self._record_returned(attempt, attempt_result, heartbeat, coordination_token=coordination_token, input_kind=plan.input_kind)
        return result, attempt.attempt_id

    def _record_returned(
        self,
        attempt: SinkEffectAttempt,
        result: SinkEffectAttemptResult | SinkEffectAttemptRefusal,
        heartbeat: _SinkEffectLeaseHeartbeat | None,
        *,
        coordination_token: CoordinationToken,
        input_kind: SinkEffectInputKind | None = None,
    ) -> SinkEffectAttempt:
        """Keep the caller's evidence when a new owner must resolve the intent."""
        try:
            if heartbeat is not None:
                try:
                    heartbeat.refresh_and_check(coordination_token=coordination_token)
                except BaseException:
                    self._effects.mark_response_lost(
                        attempt.attempt_id, coordination_token=coordination_token, member_timing=result.member_timing
                    )
                    raise
            if input_kind is not None:
                self._guard_export_result(input_kind)
            return self._effects.record_attempt_result(result, coordination_token=coordination_token)
        except (RunLeadershipLostError, LandscapeRecordError) as failure:
            if (
                isinstance(failure, LandscapeRecordError)
                and self._require_effect(attempt.effect_id).generation == attempt.generation
                and self._effects.lease_validity_seconds(attempt.effect_id) is not None
            ):
                raise
            self._effects.record_attempt_result(result, coordination_token=coordination_token, late_return=attempt)
            raise

    @staticmethod
    def _reconcile_request_hash(plan: SinkEffectPlan) -> str:
        return reconcile_request_hash(plan)

    @staticmethod
    def _commit_request_hash(plan: SinkEffectPlan) -> str:
        return stable_hash({"effect_id": plan.effect_id, "plan_hash": plan.plan_hash, "schema": "sink-effect-commit-request-v1"})

    def _close_abandoned_attempts(
        self,
        effect_id: str,
        *,
        actions: tuple[SinkEffectAttemptAction, ...],
        recovery_lease: SinkEffectLease | None = None,
        coordination_token: CoordinationToken,
    ) -> None:
        for attempt in self._effects.get_attempts(effect_id):
            if attempt.action in actions and attempt.state is SinkEffectAttemptState.INTENT:
                self._effects.mark_response_lost(attempt.attempt_id, recovery_lease=recovery_lease, coordination_token=coordination_token)

    def _build_returned_record(
        self,
        attempt_id: str,
        build: Callable[[], SinkEffectAttemptResult],
        *,
        coordination_token: CoordinationToken,
        member_timing: MemberCallTiming | None = None,
        limiter_refusal: LimiterWaitExceeded | None = None,
    ) -> SinkEffectAttemptResult:
        """Validate a returned provider result into its attempt record.

        Runs only after the call returned and passed its fault seam,
        so the provider's answer is held here. A refusal of that answer's
        content, the external system's Tier 3 data (a ValueError or a
        LandscapeRecordError), is recorded as RESULT_REFUSED with its closed
        type name from ``_refusal_type_name``. A diverted local refusal
        retains its own delivery evidence even if the envelope fails.
        Anything else (an
        ELSPETH bug, including a plugin contract break, which is a bug in our
        plugin's code, or an interrupt) keeps the plain unrecorded
        classification, which asserts nothing, and re-raises.
        """
        try:
            return build()
        except BaseException as exc:
            if limiter_refusal is not None:
                if member_timing is None:
                    raise FrameworkBugError("A member refusal requires transport measurements") from exc
                # Losing the separate diversion envelope cannot change known delivery.
                self._effects.record_attempt_result(
                    SinkEffectAttemptRefusal(attempt_id, limiter_refusal, member_timing), coordination_token=coordination_token
                )
            elif isinstance(exc, LandscapeRecordError | ValueError):
                self._effects.mark_response_lost(
                    attempt_id,
                    coordination_token=coordination_token,
                    cause=SinkEffectResponseLostCause.RESULT_REFUSED,
                    refusal_type=_refusal_type_name(exc),
                    member_timing=member_timing,
                )
            else:
                self._effects.mark_response_lost(attempt_id, coordination_token=coordination_token, member_timing=member_timing)
            raise

    # The decoder validates the durable envelope against the action it was
    # asked for — an INSPECT row whose evidence_json carries a commit envelope
    # raises "envelope is divergent" rather than returning the wrong member of
    # the union — so the action fixes the result type. Declaring that here
    # keeps the narrowing static instead of re-asserting it at each call site.
    @overload
    def _returned_attempt(
        self,
        history: Sequence[SinkEffectAttempt],
        *,
        action: Literal[SinkEffectAttemptAction.INSPECT],
        request_hash: str,
        started_after: datetime | None = None,
        member_ordinal: int | None = None,
    ) -> tuple[SinkEffectInspection, SinkEffectAttempt] | None: ...

    @overload
    def _returned_attempt(
        self,
        history: Sequence[SinkEffectAttempt],
        *,
        action: Literal[SinkEffectAttemptAction.COMMIT],
        request_hash: str,
        started_after: datetime | None = None,
        member_ordinal: int | None = None,
    ) -> tuple[SinkEffectCommitResult, SinkEffectAttempt] | None: ...

    @overload
    def _returned_attempt(
        self,
        history: Sequence[SinkEffectAttempt],
        *,
        action: Literal[SinkEffectAttemptAction.RECONCILE],
        request_hash: str,
        started_after: datetime | None = None,
        member_ordinal: int | None = None,
    ) -> tuple[SinkEffectReconcileResult, SinkEffectAttempt] | None: ...

    def _returned_attempt(
        self,
        history: Sequence[SinkEffectAttempt],
        *,
        action: SinkEffectAttemptAction,
        request_hash: str,
        started_after: datetime | None = None,
        member_ordinal: int | None = None,
    ) -> tuple[SinkEffectReturnedResult, SinkEffectAttempt] | None:
        winners = [
            attempt
            for attempt in history
            if attempt.action is action
            and attempt.member_ordinal == member_ordinal
            and attempt.request_hash == request_hash
            and attempt.state is SinkEffectAttemptState.RETURNED
            and (started_after is None or self._utc(attempt.started_at) > self._utc(started_after))
        ]
        if not winners:
            return None
        winner = winners[-1]
        if winner.evidence_json is None:
            raise LandscapeRecordError("returned sink effect attempt is missing its durable result")
        result = decode_sink_effect_returned_result(action, winner.evidence_json)
        for attempt in winners[:-1]:
            if attempt.evidence_json is None or decode_sink_effect_returned_result(action, attempt.evidence_json) != result:
                raise LandscapeRecordError("same sink effect request has divergent durable returned results")
        return result, winner

    def _latest_attempt(
        self,
        history: Sequence[SinkEffectAttempt],
        *,
        action: SinkEffectAttemptAction,
        state: SinkEffectAttemptState,
        member_ordinal: int | None = None,
    ) -> SinkEffectAttempt | None:
        attempts = [
            attempt
            for attempt in history
            if attempt.action is action and attempt.state is state and attempt.member_ordinal == member_ordinal
        ]
        return attempts[-1] if attempts else None

    @staticmethod
    def _utc(value: datetime) -> datetime:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    def _finalize(
        self,
        *,
        effect_id: str,
        request: SinkEffectExecutionRequest,
        lease: SinkEffectLease,
        heartbeat: _SinkEffectLeaseHeartbeat,
        descriptor: ArtifactDescriptor,
        evidence: Mapping[str, object],
        accepted_ordinals: tuple[int, ...],
        diverted_ordinals: tuple[int, ...],
        attempt_id: str,
        evidence_kind: Literal["returned", "reconciled"],
        reconcile_kind: SinkEffectReconcileKind | None,
        coordination_token: CoordinationToken,
    ) -> SinkEffectFinalizationResult:
        by_ordinal = {member.ordinal: member for member in request.finalization_members}
        try:
            members = tuple(by_ordinal[ordinal] for ordinal in accepted_ordinals)
        except KeyError as exc:
            raise LandscapeRecordError(f"sink result accepted unknown member ordinal {exc.args[0]}") from exc
        # Retire and join the background renewer before our own terminal CAS.
        # A beat after FINALIZED would correctly fail the repository's live-
        # lease fence but would be our retirement, not a rival takeover. The
        # synchronous final refresh proves exact authority at the handoff;
        # finalize rechecks owner, generation, and expiry under its row locks.
        heartbeat.stop()
        heartbeat.refresh_and_check(coordination_token=coordination_token)
        self._guard_export_result(request.reservation.input_kind)
        return self._effects.finalize(
            SinkEffectFinalizeRequest(
                effect_id=effect_id,
                lease_owner=lease.owner,
                generation=lease.generation,
                descriptor=descriptor,
                publication_performed=True,
                publication_evidence_kind=evidence_kind,
                accepted_ordinals=accepted_ordinals,
                diverted_ordinals=diverted_ordinals,
                evidence=evidence,
                members=members,
                attempt_id=attempt_id,
                reconcile_kind=reconcile_kind,
            ),
            coordination_token=coordination_token,
        )

    def _finalize_no_publication(
        self,
        effect: SinkEffect,
        plan: SinkEffectPlan,
        request: SinkEffectExecutionRequest,
        *,
        coordination_token: CoordinationToken,
    ) -> SinkEffectFinalizationResult:
        if plan.expected_descriptor is None:
            raise LandscapeRecordError("no-publication effect requires its precomputed descriptor")
        try:
            publication_kind = plan.safe_evidence["publication_kind"]
        except KeyError as exc:
            raise LandscapeRecordError("no-publication effect is missing publication evidence") from exc
        if publication_kind in {"inherited", "reaffirmed"}:
            # A reaffirmed effect never touched the remote target either (it
            # proved the existing object's content already matches), so it
            # is audited and walked back through predecessor chains exactly
            # like an inherited no-op.
            evidence_kind: Literal["inherited", "virtual"] = "inherited"
        elif publication_kind == "virtual":
            evidence_kind = "virtual"
        else:
            raise LandscapeRecordError("no-publication effect requires inherited, virtual, or reaffirmed publication evidence")
        accepted, diverted = self._prepared_partition(effect.effect_id, request)
        by_ordinal = {member.ordinal: member for member in request.finalization_members}
        self._guard_export_result(request.reservation.input_kind)
        return self._effects.finalize(
            SinkEffectFinalizeRequest(
                effect_id=effect.effect_id,
                lease_owner=None,
                generation=effect.generation,
                descriptor=plan.expected_descriptor,
                publication_performed=False,
                publication_evidence_kind=evidence_kind,
                accepted_ordinals=accepted,
                diverted_ordinals=diverted,
                evidence=plan.safe_evidence,
                members=tuple(by_ordinal[ordinal] for ordinal in accepted),
            ),
            coordination_token=coordination_token,
        )

    def _prepared_partition(
        self,
        effect_id: str,
        request: SinkEffectExecutionRequest,
    ) -> tuple[tuple[int, ...], tuple[int, ...]]:
        durable = self._effects.get_members(effect_id)
        requested = {member.ordinal for member in request.finalization_members}
        if {member.ordinal for member in durable} != requested:
            raise LandscapeRecordError("prepared sink effect partition does not cover the requested members")
        accepted = tuple(member.ordinal for member in durable if member.prepared_disposition == "accepted")
        diverted = tuple(member.ordinal for member in durable if member.prepared_disposition == "diverted")
        if tuple(sorted((*accepted, *diverted))) != tuple(sorted(requested)):
            raise LandscapeRecordError("prepared sink effect members do not carry a complete disposition partition")
        return accepted, diverted

    def _context(self, effect: SinkEffect) -> RestrictedSinkEffectContext:
        run = self._factory.run_lifecycle.get_run(effect.run_id)
        if run is None:
            raise LandscapeRecordError(f"sink effect run {effect.run_id!r} does not exist")
        operation = next(
            (item for item in self._factory.execution.get_operations_for_run(effect.run_id) if item.sink_effect_id == effect.effect_id),
            None,
        )
        if operation is None:
            raise LandscapeRecordError("sink effect stable operation does not exist")
        return RestrictedSinkEffectContext(
            run_id=effect.run_id,
            run_started_at=run.started_at,
            operation_id=operation.operation_id,
            sink_node_id=effect.sink_node_id,
        )

    def _require_predecessor(self, effect: SinkEffect) -> None:
        if effect.predecessor_effect_id is None:
            return
        predecessor = self._effects.get_effect(effect.predecessor_effect_id)
        if predecessor is None or predecessor.state is not SinkEffectState.FINALIZED:
            raise SinkEffectPredecessorPending(f"sink effect {effect.effect_id} is waiting for predecessor {effect.predecessor_effect_id}")

    def _predecessor_descriptor(self, effect: SinkEffect) -> ArtifactDescriptor | None:
        """What an earlier effect of this output published last, or None if none of them did."""
        try:
            return self._effects.published_before(effect.effect_id, predecessor_effect_id=effect.predecessor_effect_id)
        except SinkEffectPredecessorOpenError as exc:
            raise SinkEffectPredecessorPending(str(exc)) from exc

    def _load_finalized(self, effect_id: str) -> SinkEffectFinalizationResult:
        effect = self._require_effect(effect_id)
        if effect.state is not SinkEffectState.FINALIZED:
            raise LandscapeRecordError("reservation classified a non-finalized effect as finalized")
        artifacts = self._factory.execution.get_artifacts(effect.run_id, sink_node_id=effect.sink_node_id)
        artifact = next((item for item in artifacts if item.sink_effect_id == effect.effect_id), None)
        if artifact is None:
            raise LandscapeRecordError("finalized sink effect is missing its artifact")
        return SinkEffectFinalizationResult(effect=effect, artifact=artifact, state_ids=(), outcome_ids=())

    def _require_effect(self, effect_id: str) -> SinkEffect:
        effect = self._effects.get_effect(effect_id)
        if effect is None:
            raise LandscapeRecordError(f"sink effect {effect_id!r} does not exist")
        return effect

    def _fault(self, seam: SinkEffectExecutionSeam) -> None:
        if self._fault_hook is not None:
            self._fault_hook(seam)


__all__ = [
    "SinkEffectCoordinator",
    "SinkEffectExecutionRequest",
    "SinkEffectExecutionSeam",
    "SinkEffectInjectedFault",
    "SinkEffectLeaseHeld",
    "SinkEffectPredecessorPending",
    "SinkEffectUnknownError",
]
