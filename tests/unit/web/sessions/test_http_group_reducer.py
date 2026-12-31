"""HTTP exception selection and mounted route templates."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import structlog
from fastapi import FastAPI, HTTPException, Request
from structlog.testing import capture_logs

import elspeth.contracts.errors as contract_errors
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.auth.models import UserIdentity
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.sessions.composer_operations import is_durable_error_http_status
from elspeth.web.sessions.http_group_reduction import (
    PUBLIC_REFUSALS,
    http_route_template,
    preserve_http_exception_context,
    reduce_for_http,
)
from elspeth.web.sessions.routes.composer import proposals
from elspeth.web.sessions.schemas import RejectProposalRequest
from tests.fixtures import composer_operation_store

operation_store = composer_operation_store.operation_store

_ROUTE = "/api/sessions/{session_id}/proposals/{proposal_id}/reject"
_PRIVATE_DETAIL = "row-secret-marker"


@pytest.mark.asyncio
async def test_http_route_template_returns_the_mounted_template() -> None:
    app = FastAPI()

    @app.get("/items/{item_id}")
    async def item(request: Request) -> str:
        return http_route_template(request)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/items/42")

    assert response.status_code == 200
    assert response.json() == "/items/{item_id}"


def test_http_route_template_raises_without_a_matched_route() -> None:
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})

    with pytest.raises(KeyError, match="route"):
        http_route_template(request)


def test_non_group_preserves_identity() -> None:
    error = HTTPException(status_code=422)
    assert reduce_for_http(error, method="POST", route=_ROUTE) is error


@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "nested"])
def test_cancellation_group_preserves_identity(nested: bool) -> None:
    cancellation = asyncio.CancelledError()
    tail = BaseExceptionGroup("nested", [RuntimeError(), cancellation]) if nested else cancellation
    group = BaseExceptionGroup("originals", [HTTPException(status_code=422), AuditIntegrityError("integrity"), tail])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is group


def test_nested_groups_use_left_to_right_leaf_order() -> None:
    first_refusal = HTTPException(status_code=422)
    group = ExceptionGroup(
        "originals",
        [
            SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED),
            ExceptionGroup("nested", [ExceptionGroup("deeper", [first_refusal])]),
            HTTPException(status_code=409),
        ],
    )
    assert reduce_for_http(group, method="POST", route=_ROUTE) is first_refusal


def test_t1_public_refusal_cannot_mask_tier_1() -> None:
    integrity = AuditIntegrityError("integrity")
    group = ExceptionGroup("originals", [HTTPException(status_code=422), integrity])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is integrity


def test_t1b_fence_loss_cannot_mask_tier_1() -> None:
    integrity = AuditIntegrityError("integrity")
    group = ExceptionGroup("originals", [SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED), integrity])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is integrity


def test_public_refusal_beats_fence_loss() -> None:
    refusal = HTTPException(status_code=422)
    group = ExceptionGroup("originals", [SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED), refusal])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is refusal


@pytest.mark.parametrize(("status", "accepted"), [(204, False), (301, False), (304, False), (400, True), (599, True), (600, False)])
def test_durable_error_http_status_domain(status: int, accepted: bool) -> None:
    assert is_durable_error_http_status(status) is accepted


def test_http_204_and_fence_loss_preserve_group() -> None:
    group = ExceptionGroup("originals", [HTTPException(status_code=204), SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is group


def test_http_304_and_409_preserve_group() -> None:
    group = ExceptionGroup("originals", [HTTPException(status_code=304), HTTPException(status_code=409)])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is group


@pytest.mark.parametrize("status", [400, 422, 499])
def test_http_4xx_refusal_reduces_group_with_fence_loss(status: int) -> None:
    refusal = HTTPException(status_code=status, detail="client refusal")
    group = ExceptionGroup("originals", [refusal, SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is refusal


@pytest.mark.parametrize("statuses", [(503, 422), (422, 503), (422, 599)])
def test_http_5xx_and_refusal_preserve_group(statuses: tuple[int, int]) -> None:
    group = ExceptionGroup("originals", [HTTPException(status_code=status, detail="HTTP error") for status in statuses])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is group


def test_first_tier_1_leaf_wins() -> None:
    first_integrity = AuditIntegrityError("first integrity")
    group = ExceptionGroup("originals", [RuntimeError(), first_integrity, AuditIntegrityError("second integrity")])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is first_integrity


def test_first_fence_loss_wins_and_both_reasons_are_recorded() -> None:
    first_fence = SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)
    second_fence = SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
    group = ExceptionGroup("originals", [first_fence, second_fence])
    with capture_logs() as logs:
        assert reduce_for_http(group, method="POST", route=_ROUTE) is first_fence
    (record,) = logs
    assert record["fence_reasons"] == ("lease_expired", "stale_epoch")
    assert record["fence_loss_count"] == 2


def test_reduction_record_deduplicates_fence_reasons_and_counts_every_leaf() -> None:
    reasons = (FenceLossReason.LEASE_EXPIRED, FenceLossReason.STALE_EPOCH)
    fences = [SessionOperationFenceLost(reason) for reason in reasons * 5]
    group = ExceptionGroup("originals", [fences[0], ExceptionGroup("nested", fences[1:])])

    with capture_logs() as logs:
        assert reduce_for_http(group, method="POST", route=_ROUTE) is fences[0]

    (record,) = logs
    assert record["fence_reasons"] == tuple(reason.value for reason in reasons)
    assert record["fence_loss_count"] == len(fences)


def test_fence_reason_record_is_bounded_by_the_enum() -> None:
    assert len(FenceLossReason) <= 6, "The reduction record keeps every distinct reason. Re-examine this bound if the enum grows past six."
    reasons = tuple(FenceLossReason)
    fences = [SessionOperationFenceLost(reason) for reason in reasons]
    group = ExceptionGroup("originals", fences)

    with capture_logs() as logs:
        assert reduce_for_http(group, method="POST", route=_ROUTE) is fences[0]

    (record,) = logs
    assert record["fence_reasons"] == tuple(reason.value for reason in reasons)
    assert record["fence_loss_count"] == len(reasons)


def test_fault_only_group_preserves_identity() -> None:
    group = ExceptionGroup("originals", [RuntimeError(), KeyError()])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is group


def test_n4_fault_and_fence_loss_group_preserves_identity() -> None:
    group = ExceptionGroup("originals", [SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED), KeyError()])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is group


def test_loser_notes_and_recorded_class_names_are_bounded() -> None:
    winner = AuditIntegrityError("integrity")
    winner.add_note("existing note")
    losers = [
        LookupError(_PRIVATE_DETAIL),
        KeyError(),
        ValueError(),
        TypeError(),
        RuntimeError(),
        OSError(),
        ArithmeticError(),
        AssertionError(),
        EOFError(),
        IndexError(),
    ]
    group = ExceptionGroup("originals", [winner, *losers])
    with capture_logs() as logs:
        assert reduce_for_http(group, method="POST", route=_ROUTE) is winner
    assert winner.__notes__[0] == "existing note"
    named_notes = winner.__notes__[1:-1]
    assert len(named_notes) == 8
    for note, loser in zip(named_notes, losers[:8], strict=True):
        assert type(loser).__name__ in note
    assert "2 additional leaves" in winner.__notes__[-1]
    assert _PRIVATE_DETAIL not in "\n".join(winner.__notes__)
    (record,) = logs
    assert record["losers"] == tuple(type(loser).__name__ for loser in losers[:8])
    assert record["loser_count"] == 10


def test_reducer_preserves_existing_cause_context_and_suppression() -> None:
    winner = HTTPException(status_code=422)
    cause, context = ValueError(), RuntimeError()
    winner.__cause__ = cause
    winner.__context__ = context
    winner.__suppress_context__ = False
    group = ExceptionGroup("originals", [winner, SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)])
    assert reduce_for_http(group, method="POST", route=_ROUTE) is winner
    assert winner.__cause__ is cause
    assert winner.__context__ is context
    assert winner.__suppress_context__ is False


def test_b1_raising_inside_except_preserves_winner_context() -> None:
    winner = AuditIntegrityError("integrity")
    context = OSError()
    winner.__context__ = context
    group = ExceptionGroup("originals", [HTTPException(status_code=422), winner])

    def raise_for_http(active: BaseExceptionGroup) -> None:
        with preserve_http_exception_context(active):
            raise reduce_for_http(active, method="POST", route=_ROUTE)

    with pytest.raises(AuditIntegrityError) as raised:
        try:
            raise group
        except BaseExceptionGroup as active:
            raise_for_http(active)

    assert raised.value is winner
    assert winner.__context__ is context
    assert winner.__suppress_context__ is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reduce", [True, False], ids=["reduced-preparation-leaf", "unreduced-group"])
async def test_rejection_preparation_preserves_exception_chain(operation_store, monkeypatch, reduce: bool) -> None:
    """B2 control: the active preparation exception can itself win the raise."""
    _, repository, _, service, session_id = operation_store
    preparation = AuditIntegrityError("integrity") if reduce else KeyError("unclassified")
    cause, context = ValueError(), OSError()
    preparation.__cause__ = cause
    preparation.__context__ = context
    preparation.__suppress_context__ = False
    fence = SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)

    async def fail_preparation(*args, **kwargs):
        raise preparation

    release = repository.release_at_close

    def lose_fence_on_close(operation_context):
        release(operation_context)
        raise fence

    monkeypatch.setattr(proposals, "read_composition_rejection_authority", fail_preparation)
    monkeypatch.setattr(repository, "release_at_close", lose_fence_on_close)
    app = FastAPI()
    app.state.session_service = service
    app.state.settings = SimpleNamespace(auth_provider="local")
    proposal_id = uuid4()
    request = Request(
        {
            "type": "http",
            "app": app,
            "method": "POST",
            "path": f"/api/sessions/{session_id}/proposals/{proposal_id}/reject",
            "route": SimpleNamespace(path=_ROUTE),
        }
    )
    expected = AuditIntegrityError if reduce else ExceptionGroup

    with pytest.raises(expected) as raised:
        await proposals.reject_composition_proposal(
            session_id, proposal_id, RejectProposalRequest(), request, UserIdentity(user_id="alice", username="alice")
        )

    if reduce:
        assert raised.value is preparation
    else:
        assert isinstance(raised.value, ExceptionGroup)
        assert raised.value.exceptions == (preparation, fence)
        assert raised.value.__cause__ is preparation
        assert raised.value.__context__ is preparation
        assert raised.value.__suppress_context__ is True
    assert preparation.__cause__ is cause
    assert preparation.__context__ is context
    assert preparation.__suppress_context__ is False


def test_reduction_record_has_exact_fields() -> None:
    winner = AuditIntegrityError("integrity")
    group = ExceptionGroup(
        "originals",
        [
            HTTPException(status_code=422, detail=_PRIVATE_DETAIL),
            SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH),
            winner,
            HTTPException(status_code=409),
            SessionOperationFenceLost(FenceLossReason.STALE_EPOCH),
        ],
    )
    with capture_logs() as logs:
        assert reduce_for_http(group, method="POST", route=_ROUTE) is winner
    (record,) = logs
    assert record.keys() == {
        "event",
        "log_level",
        "winner",
        "losers",
        "loser_count",
        "tier1_loser_sites",
        "fence_reasons",
        "fence_loss_count",
        "method",
        "route",
    }
    assert record == {
        "event": "http_exception_group_reduced",
        "log_level": "warning",
        "winner": "AuditIntegrityError",
        "losers": ("HTTPException", "SessionOperationFenceLost"),
        "loser_count": 4,
        "tier1_loser_sites": (),
        "fence_reasons": ("token_mismatch", "stale_epoch"),
        "fence_loss_count": 2,
        "method": "POST",
        "route": _ROUTE,
    }
    assert all(_PRIVATE_DETAIL not in str(value) for value in record.values())


def _raise_first_integrity_error() -> None:
    raise AuditIntegrityError(_PRIVATE_DETAIL)


def _raise_second_integrity_error() -> None:
    raise AuditIntegrityError(_PRIVATE_DETAIL)


def _raised_integrity_error(raise_error: Callable[[], None]) -> AuditIntegrityError:
    with pytest.raises(AuditIntegrityError) as caught:
        raise_error()
    return caught.value


def _raised_integrity_error_without_module(line: int = 1) -> AuditIntegrityError:
    with pytest.raises(AuditIntegrityError) as caught:
        exec("\n" * (line - 1) + "raise error", {"error": AuditIntegrityError(_PRIVATE_DETAIL)})
    return caught.value


def test_reduction_record_keeps_each_tier1_losers_own_site() -> None:
    winner = _raised_integrity_error_without_module()
    first = _raised_integrity_error(_raise_first_integrity_error)
    second = _raised_integrity_error(_raise_second_integrity_error)
    group = ExceptionGroup("originals", [winner, first, second])
    with capture_logs() as logs:
        assert reduce_for_http(group, method="POST", route=_ROUTE) is winner
    (record,) = logs
    assert record["tier1_loser_sites"] == (
        f"{__name__}:{_raise_first_integrity_error.__code__.co_firstlineno + 1}",
        f"{__name__}:{_raise_second_integrity_error.__code__.co_firstlineno + 1}",
    )


def test_reduction_record_uses_marker_for_tier1_loser_without_module() -> None:
    winner = AuditIntegrityError("winner")
    group = ExceptionGroup("originals", [winner, _raised_integrity_error_without_module()])
    with capture_logs() as logs:
        assert reduce_for_http(group, method="POST", route=_ROUTE) is winner
    (record,) = logs
    assert record["tier1_loser_sites"] == ("<no-module>:1",)


def test_reduction_record_keeps_named_and_unnamed_tier1_loser_sites() -> None:
    winner = AuditIntegrityError("winner")
    first = _raised_integrity_error(_raise_first_integrity_error)
    second = _raised_integrity_error_without_module()
    group = ExceptionGroup("originals", [winner, first, second])
    with capture_logs() as logs:
        assert reduce_for_http(group, method="POST", route=_ROUTE) is winner
    (record,) = logs
    assert record["event"] == "http_exception_group_reduced"
    assert record["tier1_loser_sites"] == (
        f"{__name__}:{_raise_first_integrity_error.__code__.co_firstlineno + 1}",
        "<no-module>:1",
    )


def test_reduction_record_uses_marker_for_unraised_tier1_loser() -> None:
    winner = AuditIntegrityError("winner")
    group = ExceptionGroup("originals", [winner, AuditIntegrityError(_PRIVATE_DETAIL)])
    with capture_logs() as logs:
        assert reduce_for_http(group, method="POST", route=_ROUTE) is winner
    (record,) = logs
    assert record["tier1_loser_sites"] == ("<unraised>",)


def test_reduction_record_deduplicates_and_bounds_tier1_loser_sites() -> None:
    winner = AuditIntegrityError("winner")
    duplicate_site = _raised_integrity_error_without_module()
    distinct_sites = [_raised_integrity_error_without_module(line) for line in range(1, 10)]
    group = ExceptionGroup("originals", [winner, RuntimeError(), duplicate_site, *distinct_sites])
    with capture_logs() as logs:
        assert reduce_for_http(group, method="POST", route=_ROUTE) is winner
    (record,) = logs
    assert record["loser_count"] == 11
    assert record["tier1_loser_sites"] == tuple(f"<no-module>:{line}" for line in range(1, 9))


def test_no_record_when_no_leaf_is_dropped() -> None:
    bare = HTTPException(status_code=422)
    fault_group = ExceptionGroup("fault", [RuntimeError(), KeyError()])
    cancelled_group = BaseExceptionGroup("cancellation", [bare, asyncio.CancelledError()])
    single_leaf_group = ExceptionGroup("single leaf", [bare])
    with capture_logs() as logs:
        assert reduce_for_http(bare, method="POST", route=None) is bare
        assert reduce_for_http(fault_group, method="POST", route=None) is fault_group
        assert reduce_for_http(cancelled_group, method="POST", route=None) is cancelled_group
        assert reduce_for_http(single_leaf_group, method="POST", route=None) is bare
    assert logs == []


def test_recovery_logging_failure_preserves_winner_unless_tier_1(monkeypatch) -> None:
    def fail_logging(error: Exception):
        def fail(event, method_name, event_dict):
            raise error

        monkeypatch.setattr(structlog, "get_logger", lambda name: structlog.wrap_logger(None, processors=[fail]))

    winner = HTTPException(status_code=422)
    group = ExceptionGroup("originals", [winner, SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)])
    fail_logging(RuntimeError("ordinary logging failure"))
    assert reduce_for_http(group, method="POST", route=_ROUTE) is winner

    integrity = AuditIntegrityError("logging integrity failure")
    fail_logging(integrity)
    with pytest.raises(AuditIntegrityError) as raised:
        reduce_for_http(group, method="POST", route=_ROUTE)
    assert raised.value is integrity


def test_public_refusal_tuple_is_disjoint_from_tier_1_and_fence_loss() -> None:
    assert len(PUBLIC_REFUSALS) == len(set(PUBLIC_REFUSALS)) == 20
    assert issubclass(AuditIntegrityError, contract_errors.TIER_1_ERRORS)
    for refusal in PUBLIC_REFUSALS:
        assert not issubclass(refusal, contract_errors.TIER_1_ERRORS)
        assert not issubclass(refusal, SessionOperationFenceLost)
