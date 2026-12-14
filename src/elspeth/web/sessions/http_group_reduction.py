"""Select the exception presented at HTTP after recorders have seen the original."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

import structlog
from starlette.exceptions import HTTPException as StarletteHTTPException

import elspeth.contracts.errors as contract_errors
from elspeth.web.coordination.contracts import SessionOperationFenceLost
from elspeth.web.coordination.repository import SessionOperationConflictError
from elspeth.web.credential_guard import CredentialMaterialRefused
from elspeth.web.interpretation_state import UnregisteredStoredDecisionReviewError
from elspeth.web.sessions.composer_operations import is_durable_error_http_status
from elspeth.web.sessions.prompt_file_approval import PromptFileApprovalStale
from elspeth.web.sessions.prompt_file_review import PromptFileReviewStale
from elspeth.web.sessions.protocol import (
    InterpretationEventAlreadyResolvedError,
    InterpretationEventNotFoundError,
    InterpretationNodeMissingError,
    InterpretationNodePluginMutatedError,
    InterpretationPlaceholderConsumedError,
    InterpretationSourceDataContractDriftError,
    InterpretationUnsupportedChoiceError,
    PromptReviewAnchorRequiredError,
    PromptReviewAnchorUnexpectedError,
    PromptReviewSnapshotMissingError,
    PromptReviewStaleError,
    RunAlreadyActiveError,
    SessionReceiptInProgressError,
    StaleComposeStateError,
)

PUBLIC_REFUSALS: tuple[type[BaseException], ...] = (
    StarletteHTTPException,
    CredentialMaterialRefused,
    StaleComposeStateError,
    RunAlreadyActiveError,
    UnregisteredStoredDecisionReviewError,
    SessionOperationConflictError,
    InterpretationEventAlreadyResolvedError,
    InterpretationEventNotFoundError,
    InterpretationNodeMissingError,
    InterpretationNodePluginMutatedError,
    InterpretationSourceDataContractDriftError,
    InterpretationPlaceholderConsumedError,
    InterpretationUnsupportedChoiceError,
    PromptReviewAnchorRequiredError,
    PromptReviewAnchorUnexpectedError,
    PromptReviewStaleError,
    PromptReviewSnapshotMissingError,
    PromptFileApprovalStale,
    PromptFileReviewStale,
    SessionReceiptInProgressError,
)


@dataclass(frozen=True, slots=True)
class HttpGroupReductionCallPlace:
    module: str
    qualname: str
    kind: Literal[1, 2, 3]
    test: str


CALL_PLACES: tuple[HttpGroupReductionCallPlace, ...] = (
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.pipeline_rejection_custody",
        qualname="raise_required_proposal_failure",
        kind=1,
        test="tests/unit/web/sessions/test_route_group_reduction_http.py::test_r1_accept_groups_expired_write_and_renewal",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.composer.proposals",
        qualname="accept_composition_proposal",
        kind=1,
        test="tests/unit/web/sessions/test_route_group_reduction_http.py::test_r4_accept_without_draft_hash_and_with_expired_lease",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.composer.proposals",
        qualname="reject_composition_proposal",
        kind=1,
        test="tests/unit/web/sessions/test_http_group_reducer.py::test_rejection_preparation_preserves_exception_chain",
    ),
)

_MAX_NAMED_LOSERS = 8


def _group_leaves(group: BaseExceptionGroup[BaseException]) -> list[BaseException]:
    pending = list(reversed(group.exceptions))
    leaves: list[BaseException] = []
    while pending:
        current = pending.pop()
        if isinstance(current, BaseExceptionGroup):
            pending.extend(reversed(current.exceptions))
        else:
            leaves.append(current)
    return leaves


def _record_reduction(
    winner: BaseException,
    losers: list[BaseException],
    leaves: list[BaseException],
    *,
    method: str,
    route: str | None,
) -> None:
    """Retain bounded HTTP recovery diagnostics after original outcome recording."""
    try:
        structlog.get_logger(__name__).warning(
            "http_exception_group_reduced",
            winner=type(winner).__name__,
            losers=tuple(dict.fromkeys(type(leaf).__name__ for leaf in losers))[:_MAX_NAMED_LOSERS],
            loser_count=len(losers),
            fence_reasons=tuple(leaf.reason.value for leaf in leaves if isinstance(leaf, SessionOperationFenceLost)),
            method=method,
            route=route,
        )
    except contract_errors.TIER_1_ERRORS:
        raise
    except Exception:
        # Logging is the channel of last resort: an ordinary logging-backend
        # failure must not replace the selected HTTP outcome. Registered
        # framework/audit integrity failures still escape.
        return


def _is_public_refusal(leaf: BaseException) -> bool:
    if isinstance(leaf, StarletteHTTPException):
        return is_durable_error_http_status(leaf.status_code)
    return isinstance(leaf, PUBLIC_REFUSALS)


def reduce_for_http(error: BaseException, *, method: str, route: str | None) -> BaseException:
    """Reduce only groups whose highest-priority leaf can be presented individually."""
    if not isinstance(error, BaseExceptionGroup):
        return error
    leaves = _group_leaves(error)
    if any(not isinstance(leaf, Exception) for leaf in leaves):
        return error

    tier_1_errors = contract_errors.TIER_1_ERRORS
    winner_index = next((index for index, leaf in enumerate(leaves) if isinstance(leaf, tier_1_errors)), None)
    if winner_index is None:
        if not all(_is_public_refusal(leaf) or isinstance(leaf, SessionOperationFenceLost) for leaf in leaves):
            return error
        # Once all leaves are classified, the first leaf is the fence fallback.
        winner_index = next((index for index, leaf in enumerate(leaves) if _is_public_refusal(leaf)), 0)

    winner = leaves[winner_index]
    losers = leaves[:winner_index] + leaves[winner_index + 1 :]
    for loser in losers[:_MAX_NAMED_LOSERS]:
        winner.add_note(f"HTTP exception group omitted {type(loser).__name__} under response precedence")
    if len(losers) > _MAX_NAMED_LOSERS:
        winner.add_note(f"HTTP exception group omitted {len(losers) - _MAX_NAMED_LOSERS} additional leaves")
    if losers:
        _record_reduction(winner, losers, leaves, method=method, route=route)
    return winner


@contextmanager
def preserve_http_exception_context(error: BaseException, *, group_cause: BaseException | None = None) -> Iterator[None]:
    """Keep a selected leaf's chain when the final raise handles another error.

    Python assigns the active exception as the raised leaf's context. Save
    the leaves' original state before the raise and restore the selected one.
    An explicit cause on the original group applies only if the group escapes.
    """
    if not isinstance(error, BaseExceptionGroup):
        yield
        return

    chains = (
        {id(leaf): (leaf.__context__, leaf.__suppress_context__) for leaf in _group_leaves(error)} if sys.exception() is not None else {}
    )
    try:
        yield
    except BaseException as raised:
        if raised is error and group_cause is not None:
            raised.__context__ = group_cause
            raised.__cause__ = group_cause
        elif id(raised) in chains:
            raised.__context__, raised.__suppress_context__ = chains[id(raised)]
        raise
