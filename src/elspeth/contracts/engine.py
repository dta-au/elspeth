"""Engine-related type contracts."""

import math
from dataclasses import dataclass
from typing import ClassVar, TypedDict

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import _LEGAL_TERMINAL_PAIRS, AggregationMemberAction, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.freeze import require_int
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.node_state_context import NodeStateContext, SerializedCompletionMetadata


@dataclass(frozen=True, slots=True)
class CollectorArrival:
    """One hold in plugin input order, including excluded members."""

    ref: TokenRef
    state_id: str
    lineage_path: tuple[LineageFrame, ...]
    quarantine_hash: str | None


@dataclass(frozen=True, slots=True)
class CollectorSuccessVerdict:
    """Bind the opener's flush and the ordered member holds to one release."""

    opener_token_id: str
    flush_state_id: str
    arrivals: tuple[CollectorArrival, ...]
    duration_ms: float
    metadata: SerializedCompletionMetadata


@dataclass(frozen=True, slots=True)
class CoalesceParentCompletion:
    """One parent state's terminal evidence for a durable coalesce effect."""

    parent_ref: TokenRef
    state_id: str
    duration_ms: float
    context_after: NodeStateContext | None


@dataclass(frozen=True, slots=True)
class AggregationParentDisposition:
    """One batch member's terminal disposition committed with expansion."""

    parent_ref: TokenRef
    outcome: TerminalOutcome
    path: TerminalPath
    error_hash: str | None = None


@dataclass(frozen=True, slots=True)
class AggregationResultMember:
    """One ordered member action stored in an aggregation result receipt."""

    member_ref: TokenRef
    action: AggregationMemberAction
    error_hash: str | None = None


@dataclass(frozen=True, slots=True)
class AggregationResultReceipt:
    """Durable successful aggregation output authority."""

    batch_id: str
    run_id: str
    aggregation_state_id: str
    output_mode: str
    output_shape: str
    output_hash: str
    output_refs: tuple[str, ...]
    members: tuple[AggregationResultMember, ...]
    expansion_parent_token_id: str | None


@dataclass(frozen=True, slots=True)
class CommittedAggregationChild:
    """One ordered child from a committed transform-mode aggregation receipt."""

    token_id: str
    row_id: str
    expand_group_id: str
    token_data_ref: str
    step_in_pipeline: int
    parent_token_id: str
    ordinal: int


@dataclass(frozen=True, slots=True)
class CommittedAggregationResidual:
    """Durable aggregation result whose scheduler barrier has not completed."""

    batch_id: str
    aggregation_node_id: str
    output_hash: str
    member_token_ids: tuple[str, ...]
    children: tuple[CommittedAggregationChild, ...]


@dataclass(frozen=True, slots=True)
class CommittedAggregationOutputReceipt:
    """Completed aggregation output not yet materialized as an expansion."""

    batch_id: str
    aggregation_node_id: str
    aggregation_state_id: str
    output_mode: str
    output_shape: str
    output_hash: str
    output_refs: tuple[str, ...]
    member_token_ids: tuple[str, ...]
    members: tuple[AggregationResultMember, ...]
    expansion_parent_token_id: str | None


@dataclass(frozen=True, slots=True)
class RecordedAggregationFailure:
    """A batch's recorded FAILED verdict whose members are still BLOCKED.

    Written atomically by ``ExecutionRepository.complete_aggregation_failure``
    and final: resume completes the disposition ``destination`` names for every
    member (the named ``on_error`` sink, or ``"discard"``) with the recorded
    reason, without re-invoking the batch plugin.

    Attributes:
        reason_json: The recorded bytes every member's
            ``transform_errors.error_details_json`` and the flush node_state's
            ``error_json`` carry, byte for byte.
    """

    batch_id: str
    aggregation_node_id: str
    aggregation_state_id: str
    member_token_ids: tuple[str, ...]
    reason_json: str
    destination: str


@dataclass(frozen=True, slots=True)
class CommittedCoalesceResidual:
    """Durable coalesce merge whose scheduler barrier has not completed."""

    effect_id: str
    coalesce_node_id: str
    coalesce_name: str
    row_id: str
    result_token_id: str
    result_lineage_path: tuple[LineageFrame, ...]
    result_join_group_id: str
    token_data_ref: str
    step_in_pipeline: int
    member_token_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CommittedCollectorChild:
    """An ordered release child whose payload must be reopened under the new leader."""

    token_id: str
    token_data_ref: str
    lineage_path: tuple[LineageFrame, ...]


@dataclass(frozen=True, slots=True)
class CommittedCollectorResidual:
    """Successful collector verdict awaiting publication in the scheduler journal."""

    collector_node_id: str
    collector_name: str
    group_id: str
    row_id: str
    member_token_ids: tuple[str, ...]
    quarantined_token_ids: frozenset[str]
    already_terminal: frozenset[str]
    children: tuple[CommittedCollectorChild, ...]


def read_quarantine_metadata(metadata: object, *, buffered_token_count: int) -> tuple[set[int], str | None]:
    """The quarantine positions among the ordered inputs seen by the plugin, and what makes the record unreadable, if anything."""
    if type(metadata) is not dict:
        return set(), f"success_reason.metadata={metadata!r}; expected dict when quarantine metadata is present"
    if "quarantined_indices" not in metadata:
        return set(), None

    raw_indices = metadata["quarantined_indices"]
    if type(raw_indices) is not list:
        return set(), f"quarantined_indices={raw_indices!r}; expected list[int]"

    quarantined_index_set: set[int] = set()
    for position, raw_index in enumerate(raw_indices):
        if type(raw_index) is not int:
            return set(), f"quarantined_indices[{position}]={raw_index!r}; expected int"
        if raw_index < 0 or raw_index >= buffered_token_count:
            return set(), f"quarantined_indices[{position}]={raw_index}; valid index range is 0..{buffered_token_count - 1}"
        quarantined_index_set.add(raw_index)
    return quarantined_index_set, None


def validated_quarantine_metadata(metadata: object, *, buffered_token_count: int, aggregation_name: str) -> set[int]:
    """The quarantine positions; a record that cannot be read ends the run."""
    positions, problem = read_quarantine_metadata(metadata, buffered_token_count=buffered_token_count)
    if problem is not None:
        raise OrchestrationInvariantError(f"Aggregation {aggregation_name!r} returned {problem}")
    return positions


@dataclass(frozen=True, slots=True)
class CommittedChild:
    """One ordered child token minted by a committed collector release (spec §4.2)."""

    token_id: str


@dataclass(frozen=True, slots=True)
class CommittedCollect:
    """Durable result of TokenManager.collect_tokens' strict-pop N->M release mint."""

    release_group_id: str
    children: tuple[CommittedChild, ...]


@dataclass(frozen=True, slots=True)
class BufferEntry[T]:
    """Entry emitted from the reorder buffer with timing metadata.

    This is the contracts-layer type for reorder buffer results, used by
    both the pooling subsystem (plugins/) and audit context types
    (contracts/node_state_context.py).

    Attributes:
        submit_index: Order in which item was submitted (0-indexed)
        complete_index: Order in which item completed (may differ from submit)
        result: The actual result value
        submit_timestamp: time.perf_counter() when submitted
        complete_timestamp: time.perf_counter() when completed
        buffer_wait_ms: Time spent waiting in buffer after completion
    """

    submit_index: int
    complete_index: int
    result: T
    submit_timestamp: float
    complete_timestamp: float
    buffer_wait_ms: float

    def __post_init__(self) -> None:
        require_int(self.submit_index, "BufferEntry.submit_index", min_value=0)
        require_int(self.complete_index, "BufferEntry.complete_index", min_value=0)
        if not math.isfinite(self.submit_timestamp) or self.submit_timestamp < 0:
            raise ValueError(f"BufferEntry.submit_timestamp must be non-negative and finite, got {self.submit_timestamp}")
        if not math.isfinite(self.complete_timestamp) or self.complete_timestamp < 0:
            raise ValueError(f"BufferEntry.complete_timestamp must be non-negative and finite, got {self.complete_timestamp}")
        if not math.isfinite(self.buffer_wait_ms) or self.buffer_wait_ms < 0:
            raise ValueError(f"BufferEntry.buffer_wait_ms must be non-negative and finite, got {self.buffer_wait_ms}")


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingOutcome:
    """Pending token outcome waiting for sink durability confirmation (ADR-019).

    Carries (outcome, path) pairs through the pending_tokens queue so token
    outcomes are recorded only after sink write + flush complete successfully.
    Every sink-bound token has a durable PENDING_SINK scheduler handoff by the
    time it is queued here (``accumulate_row_outcomes`` refuses one without),
    so every written batch terminalizes its scheduler rows after durability.
    """

    _REQUIRES_ERROR_HASH_PATHS: ClassVar[frozenset[TerminalPath]] = frozenset(
        {
            TerminalPath.ON_ERROR_ROUTED,
            TerminalPath.GATE_ERROR_DISCARDED,
            TerminalPath.UNROUTED,
            TerminalPath.QUARANTINED_AT_SOURCE,
            TerminalPath.SINK_FALLBACK_TO_FAILSINK,
            TerminalPath.SINK_DISCARDED,
        }
    )

    outcome: TerminalOutcome | None
    path: TerminalPath
    error_hash: str | None = None
    join_group_id: str | None = None

    def __post_init__(self) -> None:
        """Validate pair/error_hash consistency before sink side effects."""
        if self.outcome is not None and not isinstance(self.outcome, TerminalOutcome):
            raise ValueError("PendingOutcome.outcome must be TerminalOutcome or None")
        if not isinstance(self.path, TerminalPath):
            raise ValueError("PendingOutcome.path must be TerminalPath")
        if self.outcome is None:
            if self.path != TerminalPath.BUFFERED:
                raise ValueError(f"PendingOutcome with outcome=None requires path=BUFFERED, got {self.path.name}")
        elif (self.outcome, self.path) not in _LEGAL_TERMINAL_PAIRS:
            raise ValueError(f"PendingOutcome has illegal (outcome, path) pair: ({self.outcome.name}, {self.path.name})")

        if self.path in self._REQUIRES_ERROR_HASH_PATHS and (self.error_hash is None or not self.error_hash.strip()):
            raise ValueError(f"PendingOutcome with path={self.path.name} requires non-empty error_hash")
        if self.path not in self._REQUIRES_ERROR_HASH_PATHS and self.error_hash is not None:
            raise ValueError(f"PendingOutcome with path={self.path.name} must not have error_hash")

        if self.path is TerminalPath.COALESCED and self.join_group_id is None:
            raise ValueError("PendingOutcome with path=COALESCED requires join_group_id")
        if self.path is not TerminalPath.COALESCED and self.join_group_id is not None:
            raise ValueError(f"PendingOutcome with path={self.path.name} must not have join_group_id")


class RetryPolicy(TypedDict, total=False):
    """Schema for retry configuration from plugin policies.

    All fields are optional - from_policy() applies defaults.

    Attributes:
        max_attempts: Maximum number of attempts (minimum 1)
        base_delay: Initial delay between retries in seconds
        max_delay: Maximum delay between retries in seconds
        jitter: Random jitter to add to delays in seconds
        exponential_base: Exponential backoff multiplier (default 2.0)
    """

    max_attempts: int
    base_delay: float
    max_delay: float
    jitter: float
    exponential_base: float
