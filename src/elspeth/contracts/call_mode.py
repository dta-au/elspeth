"""Owned replay/verify call-port contracts used across runtime layers."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, final

from elspeth.contracts.enums import CallStatus, CallType, RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_freeze
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage

if TYPE_CHECKING:
    from elspeth.contracts import SourceProtocol
    from elspeth.contracts.audit import NodeState
    from elspeth.contracts.call_data import HTTPCallError
    from elspeth.contracts.errors import LimiterWaitExceeded


@dataclass(frozen=True, slots=True)
class ReplayCallEvidence:
    """A retained source call suitable for exact typed reconstruction."""

    source_call_id: str
    status: CallStatus
    response_data: Mapping[str, Any] | None
    error_data: Mapping[str, Any] | None
    latency_ms: float | None
    # The LLM call row retains these counters even when no response can be stored.
    token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE
    limiter_wait_ms: float | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if not self.source_call_id:
            raise ValueError("ReplayCallEvidence.source_call_id is required")
        if self.status is not CallStatus.SUCCESS and self.status is not CallStatus.ERROR:
            raise ValueError("ReplayCallEvidence requires a settled call")
        if type(self.token_usage) is not TokenUsage:
            raise TypeError("ReplayCallEvidence.token_usage must be TokenUsage")
        object.__setattr__(self, "response_data", deep_freeze(self.response_data))
        object.__setattr__(self, "error_data", deep_freeze(self.error_data))


@dataclass(frozen=True, slots=True)
class VerificationDecision:
    """Persisted comparison outcome for one current-run call."""

    current_call_id: str
    source_call_id: str | None
    is_match: bool | None
    differences: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.current_call_id:
            raise ValueError("VerificationDecision.current_call_id is required")
        if self.is_match is True and (self.source_call_id is None or self.differences):
            raise ValueError("A matching verification requires a source call and no differences")
        object.__setattr__(self, "differences", deep_freeze(self.differences))


@dataclass(frozen=True, slots=True)
class ReplaySSRFRequest:
    """Archived DNS pin for a syntax-valid URL, before network resolution."""

    original_url: str
    resolved_ip: str
    host_header: str
    port: int
    path: str
    scheme: str
    bare_hostname: str


@dataclass(frozen=True, slots=True)
class SourceCallParentIdentity:
    """Uniquely matched source audit parent for run-scoped request fields."""

    source_run_id: str
    source_node_id: str
    source_state_id: str | None
    source_operation_id: str | None
    source_token_id: str | None


@dataclass(frozen=True, slots=True)
class RuntimeRunMode:
    """Validated run mode and source run selected at admission."""

    mode: RunMode
    replay_from: str | None


@dataclass(frozen=True, slots=True)
class ArchivedCallRequestEvidence:
    """Exact parent/index source request for a typed semantic comparison."""

    source_call_id: str
    request_data: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not self.source_call_id:
            raise ValueError("ArchivedCallRequestEvidence.source_call_id is required")
        object.__setattr__(self, "request_data", deep_freeze(self.request_data))


@final
class SourceRequestNotSentError(AuditIntegrityError):
    """The matched source row has no record of the request which the current row needs.

    The source row may have failed before it sent that request. An adapter which
    records such failures reads ``state`` and repeats the recorded failure.
    ``recorded_calls`` counts the calls of the same type which the source row did
    make. Without a handler, the missing record stops the run.

    In verify, the adapter then repeats the live steps up to the recorded failure:
    it looks the name up, and asks for a token only if the source row recorded that
    it got none. It never sends the request, because there is no call to compare.
    """

    def __init__(self, message: str, *, mode: RunMode, state: NodeState, recorded_calls: int) -> None:
        super().__init__(message)
        self.mode = mode
        self.state = state
        self.recorded_calls = recorded_calls


class CallModeSession(Protocol):
    """Per-run call lookup and durable comparison authority.

    Adapters build their ordinary request DTO, then call this port before
    dispatch in replay mode. ``current_state_id`` or ``current_operation_id``
    binds the call to its audit parent; exactly one must be provided. The
    ``current_call_index`` is the index allocated by that parent. The session
    refuses ambiguous source matching and missing response payloads.
    """

    @property
    def mode(self) -> RunMode: ...

    @property
    def source_run_id(self) -> str: ...

    def source_read_scope(self, *, source: SourceProtocol, current_operation_id: str) -> AbstractContextManager[None]:
        """Admit a reviewed source-load response policy for one operation only."""
        ...

    def replay_call(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
    ) -> ReplayCallEvidence: ...

    def replay_ssrf_request(
        self,
        *,
        original_url: str,
        audited_url: str | None = None,
        call_type: CallType,
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> ReplaySSRFRequest:
        """Recover a recorded DNS pin without doing current DNS resolution.

        Raises SourceRequestNotSentError when the source row has no such request.
        The adapter may then resolve the name in verify, as that error describes.
        """
        ...

    def source_parent_identity(
        self,
        *,
        call_type: CallType,
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> SourceCallParentIdentity:
        """Bind current parent to one source parent before request matching."""
        ...

    def source_node_state(self, *, current_state_id: str) -> NodeState:
        """Read the exact source row state, including a follower with no call."""
        ...

    def source_call_count(self, *, call_type: CallType, current_state_id: str) -> int:
        """The number of calls of this type which the source row recorded."""
        ...

    def source_call_ids(self, *, call_type: CallType, current_state_id: str) -> tuple[str, ...]:
        """The calls of this type which the same attempt of the source row made. They do not change, so read them once per attempt."""
        ...

    def source_call_repeated(self, source_call_id: str) -> bool:
        """Whether this run has repeated the source call. A repeated call stays repeated."""
        ...

    def row_has_mismatch(self, *, current_state_id: str) -> bool:
        """Whether verify has already found a difference in a call or the outcome of this row."""
        ...

    def record_row_mismatch(self, *, current_state_id: str) -> None:
        """Count a verify row whose outcome differs without a call to compare.

        The run goes on with the other rows, and assert_complete reports the mismatch.
        """
        ...

    def archived_call_request(
        self,
        *,
        call_type: CallType,
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
    ) -> ArchivedCallRequestEvidence:
        """Read the exact source request without matching run-scoped fields."""
        ...

    def has_source_call(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
    ) -> bool:
        """Whether the source parent made exactly this request at this parent-local index.

        A read-only existence query on the request hash: it consumes nothing,
        admits nothing and reads no payload. Adapters whose call sequence is
        decided by a clock or a thread race in the source run use it to make
        the same decision from the archive in replay.
        """
        ...

    def admit_verify_call(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int | None,
    ) -> str:
        """Require a unique source call before a verify adapter dispatches live I/O.

        An adapter that records its semantic call after a nested transport may
        omit the not-yet-allocated index only when request hash and parent
        identify exactly one source call.
        """
        ...

    def preflight_verify_request(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> str:
        """Check a unique parent-local request, using recorded attempt order for LLM retries."""
        ...

    def preflight_verify_http_managed_identity(
        self,
        *,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> ArchivedCallRequestEvidence:
        """Require one archived MI HTTP request before DNS or token acquisition.

        Raises SourceRequestNotSentError when the source row has no such request.
        The adapter may then resolve the name or ask for a token, as that error describes.
        """
        ...

    def preflight_verify_http_request(
        self,
        *,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> ArchivedCallRequestEvidence:
        """Require one exact archived HTTP request before current DNS resolution.

        Raises SourceRequestNotSentError when the source row has no such request.
        The adapter may then resolve the name, as that error describes.
        """
        ...

    def admit_verify_http_managed_identity(
        self,
        *,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
        source_call_id: str,
    ) -> str:
        """Bind the current MI request to source identity, excluding only rotating auth."""
        ...

    def preflight_verify_operation_http_managed_identity(
        self,
        *,
        request_data: Mapping[str, Any],
        current_operation_id: str,
    ) -> ArchivedCallRequestEvidence:
        """Bind a source-load HTTP request before credential acquisition."""
        ...

    def admit_verify_operation_http_managed_identity(
        self,
        *,
        request_data: Mapping[str, Any],
        current_operation_id: str,
        current_call_index: int,
        source_call_id: str,
        refusal: LimiterWaitExceeded | HTTPCallError | None = None,
    ) -> str:
        """Bind the recorded source-load call to its pre-token identity."""
        ...

    def verify_call(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
        current_call_id: str,
        live_status: CallStatus,
        live_response_data: Mapping[str, Any] | None,
        live_error_data: Mapping[str, Any] | None,
    ) -> VerificationDecision: ...

    def assert_complete(self, *, sink_difference: str | None = None) -> None:
        """Refuse unmatched or unconsumed source calls, failed comparisons and row mismatches."""
        ...
