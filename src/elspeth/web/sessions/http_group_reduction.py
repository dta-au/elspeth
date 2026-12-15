"""Select the exception presented at HTTP after recorders have seen the original."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

import structlog
from starlette.exceptions import HTTPException as StarletteHTTPException

import elspeth.contracts.errors as contract_errors
from elspeth.web.coordination.contracts import SessionOperationFenceLost
from elspeth.web.coordination.repository import SessionOperationConflictError
from elspeth.web.credential_guard import CredentialMaterialRefused
from elspeth.web.interpretation_state import UnregisteredStoredDecisionReviewError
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

if TYPE_CHECKING:
    from types import TracebackType

    from fastapi import Request

    from elspeth.web.coordination.lifecycle import SessionOperationLease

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
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.sessions",
        qualname="register_session_routes.update_session",
        kind=2,
        test="tests/unit/web/sessions/test_route_group_reduction_http.py::test_r3_patch_after_lease_expiry",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.interpretation",
        qualname="register_interpretation_routes.resolve_interpretation",
        kind=2,
        test="tests/unit/web/sessions/test_route_lease_wrapper.py::test_resolve_translates_refusal_after_close_loses_lease",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.interpretation",
        qualname="register_interpretation_routes.opt_out_of_interpretations",
        kind=2,
        test="tests/unit/web/sessions/test_route_lease_wrapper.py::test_opt_out_reduces_write_and_close_fence_losses",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.workflow.library",
        qualname="create_library_router.publish_entry",
        kind=2,
        test="tests/unit/web/sessions/test_route_lease_wrapper.py::test_library_publish_keeps_refusal_after_close_loses_lease",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.composer.state",
        qualname="_surface_reverted_interpretation_reviews",
        kind=2,
        test="tests/unit/web/sessions/test_route_lease_wrapper.py::test_revert_repair_reduces_write_and_close_fence_losses",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.composer.tutorial_service",
        qualname="cleanup_tutorial_orphans",
        kind=2,
        test="tests/unit/web/composer/test_tutorial_cleanup_lease_loss.py::test_x1_cleanup_continues_after_first_rename_loses_lease",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.execution.routes",
        qualname="create_execution_router.evaluate_run_diagnostics",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_diagnostics_persists_original_before_final_raise[refusal]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.sessions",
        qualname="register_session_routes.fork_from_message",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_fork_reservation_reduces_without_rejoining",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.sessions",
        qualname="_close_fork_operation_leases",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_fork_cleanup_presents_integrity_leaf",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.sessions",
        qualname="register_session_routes.delete_session",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_delete_reduces_archive_escape[receipt]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.composer.state",
        qualname="revert_state",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_revert_reservation_reduces_final_escape[fence]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.composer.state",
        qualname="revert_state",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_revert_guard_reduces_final_escape[fence]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.execution.routes",
        qualname="create_execution_router.validate_session_pipeline",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[validate]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.composer.state",
        qualname="import_state_yaml",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_seed_close_presents_integrity_leaf[seed-import-yaml]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.workflow.library",
        qualname="create_library_router.fork_entry",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_seed_close_presents_integrity_leaf[seed-library-fork]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.shareable_reviews.routes",
        qualname="create_shareable_reviews_router.import_shared_pipeline",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_seed_close_presents_integrity_leaf[seed-shared-import]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.composer.state",
        qualname="seed_state_for_e2e",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[e2e-seed]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.composer.state",
        qualname="get_state_yaml",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[yaml-export]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.blobs.routes",
        qualname="create_blobs_router.create_blob_upload",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[blob-upload]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.blobs.routes",
        qualname="create_blobs_router.create_blob_inline",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[blob-inline]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.blobs.routes",
        qualname="create_blobs_router.get_blob_metadata",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[blob-metadata]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.blobs.routes",
        qualname="create_blobs_router.download_blob_content",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[blob-download]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.blobs.routes",
        qualname="create_blobs_router.preview_blob_content",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[blob-preview]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.blobs.routes",
        qualname="create_blobs_router.delete_blob",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[blob-delete]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.blobs.prompt_text_routes",
        qualname="create_prompt_text_router.save_prompt_text",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[prompt-save]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.audit_readiness.routes",
        qualname="create_audit_readiness_router.snapshot",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[audit-readiness]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.shareable_reviews.routes",
        qualname="create_shareable_reviews_router.mark_ready_for_review",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[share-ready]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.shareable_reviews.routes",
        qualname="create_shareable_reviews_router.get_shareable_files",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[share-files]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.workflow.approvals",
        qualname="create_approvals_router.request_approval",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_explicit_lease_close_presents_integrity_leaf[approval]",
    ),
    HttpGroupReductionCallPlace(
        module="elspeth.web.sessions.routes.sessions",
        qualname="_close_fork_operation_leases",
        kind=3,
        test="tests/unit/web/sessions/test_route_final_raise_reduction.py::test_fork_cleanup_records_original_nonintegrity_group_before_reduction",
    ),
)

_MAX_NAMED_LOSERS = 8
_MIN_PUBLIC_HTTP_STATUS = 400
_MAX_PUBLIC_HTTP_STATUS = 499


def http_route_template(request: Request) -> str:
    """Return the route template that a mounted endpoint's scope always carries."""
    return cast(str, request.scope["route"].path)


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


def _tier1_loser_site(loser: BaseException) -> str:
    traceback = loser.__traceback__
    if traceback is None:
        return "<unraised>"
    while traceback.tb_next is not None:
        traceback = traceback.tb_next
    frame_globals = traceback.tb_frame.f_globals
    module = frame_globals["__name__"] if "__name__" in frame_globals else "<no-module>"
    return f"{module}:{traceback.tb_lineno}"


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
        tier_1_errors = contract_errors.TIER_1_ERRORS
        loser_classes: dict[str, None] = {}
        tier1_loser_sites: dict[str, None] = {}
        for loser in losers:
            if len(loser_classes) < _MAX_NAMED_LOSERS:
                loser_classes[type(loser).__name__] = None
            if len(tier1_loser_sites) < _MAX_NAMED_LOSERS and isinstance(loser, tier_1_errors):
                tier1_loser_sites[_tier1_loser_site(loser)] = None
            if len(loser_classes) == len(tier1_loser_sites) == _MAX_NAMED_LOSERS:
                break
        fence_reasons: dict[str, None] = {}
        fence_loss_count = 0
        for leaf in leaves:
            if isinstance(leaf, SessionOperationFenceLost):
                fence_loss_count += 1
                # FenceLossReason bounds the distinct reasons.
                fence_reasons[leaf.reason.value] = None
        structlog.get_logger(__name__).warning(
            "http_exception_group_reduced",
            winner=type(winner).__name__,
            losers=tuple(loser_classes),
            loser_count=len(losers),
            tier1_loser_sites=tuple(tier1_loser_sites),
            fence_reasons=tuple(fence_reasons),
            fence_loss_count=fence_loss_count,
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
        return _MIN_PUBLIC_HTTP_STATUS <= leaf.status_code <= _MAX_PUBLIC_HTTP_STATUS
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


@dataclass(frozen=True, slots=True)
class _RouteSessionOperation:
    lease: SessionOperationLease
    method: str
    route: str | None

    async def __aenter__(self) -> SessionOperationLease:
        return await self.lease.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        exit_group: BaseExceptionGroup[BaseException] | None = None
        try:
            try:
                suppressed = await self.lease.__aexit__(exc_type, exc_value, traceback)
            except BaseExceptionGroup as error:
                exit_group = error
                raise
        finally:
            # Let the lease's raise finish unchanged unless a leaf wins.
            if exit_group is not None:
                with preserve_http_exception_context(exit_group):
                    winner = reduce_for_http(exit_group, method=self.method, route=self.route)
                    if winner is not exit_group:
                        raise winner

        if not suppressed and isinstance(exc_value, BaseExceptionGroup):
            with preserve_http_exception_context(exc_value):
                winner = reduce_for_http(exc_value, method=self.method, route=self.route)
                if winner is not exc_value:
                    raise winner
        return suppressed


def route_session_operation(lease: SessionOperationLease, *, method: str, route: str | None) -> _RouteSessionOperation:
    """Present a route-owned lease's escaping failure after lifecycle recording."""
    return _RouteSessionOperation(lease, method, route)
