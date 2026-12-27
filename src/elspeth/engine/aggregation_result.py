"""Shared validation and terminal-disposition derivation for aggregation results."""

from __future__ import annotations

from collections.abc import Sequence

from elspeth.contracts import AggregationParentDisposition, AggregationResultMember, TokenInfo, TransformResult
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.engine import read_quarantine_metadata, validated_quarantine_metadata
from elspeth.contracts.enums import AggregationMemberAction, OutputMode, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.engine._error_hash import compute_error_hash


def validated_quarantined_indices(
    result: TransformResult,
    *,
    buffered_token_count: int,
    aggregation_name: str,
) -> set[int]:
    """Extract and validate batch-transform quarantine metadata."""
    if result.success_reason is None or "metadata" not in result.success_reason:
        return set()

    return validated_quarantine_metadata(
        result.success_reason["metadata"], buffered_token_count=buffered_token_count, aggregation_name=aggregation_name
    )


def readable_quarantined_indices(result: TransformResult, *, buffered_token_count: int) -> set[int] | None:
    """The quarantine positions, or ``None`` for a record that cannot be read: ``validated_quarantined_indices`` refuses that one."""
    if result.success_reason is None or "metadata" not in result.success_reason:
        return set()
    positions, problem = read_quarantine_metadata(result.success_reason["metadata"], buffered_token_count=buffered_token_count)
    return positions if problem is None else None


def aggregation_parent_dispositions(
    tokens: Sequence[TokenInfo],
    *,
    run_id: str,
    batch_id: str,
    quarantined_indices: set[int],
) -> tuple[AggregationParentDisposition, ...]:
    """Derive the exact ordered terminal plan for a successful batch."""
    return tuple(
        AggregationParentDisposition(
            parent_ref=TokenRef(token_id=token.token_id, run_id=run_id),
            outcome=TerminalOutcome.FAILURE if index in quarantined_indices else TerminalOutcome.TRANSIENT,
            path=TerminalPath.QUARANTINED_AT_SOURCE if index in quarantined_indices else TerminalPath.BATCH_CONSUMED,
            error_hash=(compute_error_hash(f"quarantined_in_batch:{batch_id}:{index}") if index in quarantined_indices else None),
        )
        for index, token in enumerate(tokens)
    )


def aggregation_result_members(
    tokens: Sequence[TokenInfo],
    *,
    run_id: str,
    batch_id: str,
    output_mode: OutputMode,
    output_is_empty: bool,
    quarantined_indices: set[int],
) -> tuple[AggregationResultMember, ...]:
    """Derive the exact ordered receipt action for every batch member."""
    if output_mode is OutputMode.PASSTHROUGH and quarantined_indices:
        raise OrchestrationInvariantError("passthrough aggregation result cannot carry transform quarantine actions")
    members: list[AggregationResultMember] = []
    for index, token in enumerate(tokens):
        if index in quarantined_indices:
            action = AggregationMemberAction.QUARANTINE
            error_hash = compute_error_hash(f"quarantined_in_batch:{batch_id}:{index}")
        elif output_is_empty:
            action = AggregationMemberAction.DROP_FILTERED
            error_hash = None
        elif output_mode is OutputMode.TRANSFORM:
            action = AggregationMemberAction.CONSUME_BATCH
            error_hash = None
        else:
            action = AggregationMemberAction.CONTINUE_PASSTHROUGH
            error_hash = None
        members.append(
            AggregationResultMember(
                member_ref=TokenRef(token_id=token.token_id, run_id=run_id),
                action=action,
                error_hash=error_hash,
            )
        )
    return tuple(members)
