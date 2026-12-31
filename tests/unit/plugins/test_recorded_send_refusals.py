"""Replay accepts only a complete record of a row which failed before it sent a request."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast, get_args
from unittest.mock import Mock, patch

import pytest

from elspeth.contracts.audit import NodeState, NodeStateCompleted, NodeStateFailed
from elspeth.contracts.call_mode import CallModeSession, SourceRequestNotSentError
from elspeth.contracts.enums import NodeStateStatus, RunMode
from elspeth.contracts.errors import AuditIntegrityError, ExecutionError, TransformErrorReason
from elspeth.contracts.hashing import canonical_json
from elspeth.core.landscape.data_flow.serialization import record_transform_reason
from elspeth.core.security.web import DNSFailureKind, NetworkError, SSRFBlockedError, SSRFRefusalKind, parse_http_target
from elspeth.plugins.infrastructure.clients.retrieval.base import RetrievalNotSentError
from elspeth.plugins.transforms.web_scrape_errors import PageTimeLimit, page_time_limit_reason, repeat_url_refusal, row_url_policy_refusal
from elspeth.plugins.transforms.web_scrape_pagination import PageProvenance

_NOW = datetime(2026, 12, 23, tzinfo=UTC)
_IDENTITY: dict[str, Any] = {
    "state_id": "source-state",
    "token_id": "token",
    "node_id": "node",
    "step_index": 1,
    "attempt": 0,
    "claim_first_attempt": 0,
    "input_hash": "0" * 64,
    "started_at": _NOW,
    "completed_at": _NOW,
    "duration_ms": 1.0,
}
_RESOLUTION_KINDS = {"unparseable_ip", "always_blocked_range", "blocked_range", *get_args(DNSFailureKind)}
_REFUSALS = [
    *(SSRFBlockedError("refused", kind=kind) for kind in get_args(SSRFRefusalKind)),
    *(NetworkError("refused", kind=kind) for kind in get_args(DNSFailureKind)),
]


def _failed(error_json: str | None) -> NodeStateFailed:
    return NodeStateFailed(**_IDENTITY, status=NodeStateStatus.FAILED, error_json=error_json)


def _recorded(reason: TransformErrorReason) -> NodeStateFailed:
    return _failed(record_transform_reason(reason).text)


def _page(number: int, stop: Any) -> PageProvenance:
    return PageProvenance(number, "https://a.example/", "https://a.example/", "1" * 64, "2" * 64, 1, "next_link_css", stop)


def _unsent(state: NodeState, *, recorded_calls: int = 0) -> SourceRequestNotSentError:
    return SourceRequestNotSentError("missing", mode=RunMode.REPLAY, state=state, recorded_calls=recorded_calls)


def _repeat_url(unsent: SourceRequestNotSentError, *, pages: Sequence[PageProvenance] = ()) -> TransformErrorReason:
    ctx: Any = SimpleNamespace(state_id="state", call_mode_session=None)
    with patch("socket.getaddrinfo", side_effect=AssertionError("replay resolved a name")):
        refusal = repeat_url_refusal(unsent, parse_http_target("https://example.org/"), ctx, allowed_ranges=(), pages=pages)
    assert refusal is not None
    return row_url_policy_refusal(refusal)


@pytest.mark.parametrize("refusal", _REFUSALS, ids=lambda refusal: refusal.kind)
def test_only_a_refusal_by_name_resolution_stands_in_for_a_url_request(refusal: SSRFBlockedError | NetworkError) -> None:
    unsent = _unsent(_recorded(row_url_policy_refusal(refusal)))
    if refusal.kind in _RESOLUTION_KINDS:
        assert _repeat_url(unsent) == row_url_policy_refusal(refusal)
    else:
        with pytest.raises(AuditIntegrityError, match="neither a request nor a recorded refusal"):
            _repeat_url(unsent)


_DNS_REASON = row_url_policy_refusal(NetworkError("refused", kind="dns_failed"))


@pytest.mark.parametrize(
    "state",
    [
        _failed(None),
        _recorded({**_DNS_REASON, "reason": "api_error"}),
        _recorded({**_DNS_REASON, "error_type": "SSRFBlockedError"}),
        _recorded({"reason": "validation_failed", "error": _DNS_REASON["error"], "error_type": "NetworkError"}),
        _recorded({"reason": "validation_failed", "error": _DNS_REASON["error"], "cause": "dns_failed"}),
        _failed(canonical_json(ExecutionError(exception="refused", exception_type="NetworkError").to_dict())),
        NodeStateCompleted(**_IDENTITY, status=NodeStateStatus.COMPLETED, output_hash="0" * 64),
    ],
    ids=["no-error", "other-reason", "other-type", "no-cause", "no-type", "raised", "completed"],
)
def test_an_incomplete_or_contradictory_url_record_is_corrupt(state: NodeState) -> None:
    with pytest.raises(AuditIntegrityError, match="neither a request nor a recorded refusal"):
        _repeat_url(_unsent(state))


_DELIVERED = (_page(1, "followed"), _page(2, "not_followed"))


def _refused_after(*pages: PageProvenance) -> NodeStateFailed:
    return _recorded({**_DNS_REASON, "response": {"pagination_pages": [page.to_audit() for page in pages]}})


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@pytest.mark.parametrize(
    ("state", "recorded_calls", "delivered"),
    [
        (_recorded(_DNS_REASON), 1, 0),
        (_recorded(_DNS_REASON), 0, 1),
        (_recorded(_DNS_REASON), 1, 1),
        (_refused_after(*_DELIVERED), 3, 2),
        (_refused_after(*_DELIVERED), 1, 1),
        (_refused_after(*_DELIVERED), 0, 0),
        (_refused_after(_DELIVERED[0]), 2, 2),
    ],
    ids=["call-present", "call-lost", "pages-not-recorded", "extra-call", "last-call-lost", "all-calls-lost", "page-not-recorded"],
)
def test_a_url_refusal_must_follow_exactly_the_recorded_pages(state: NodeState, recorded_calls: int, delivered: int, mode: RunMode) -> None:
    unsent = SourceRequestNotSentError("missing", mode=mode, state=state, recorded_calls=recorded_calls)
    with pytest.raises(AuditIntegrityError, match="neither a request nor a recorded refusal"):
        _repeat_url(unsent, pages=_DELIVERED[:delivered])


def test_a_url_refusal_in_replay_must_follow_the_recorded_content() -> None:
    unsent = _unsent(_refused_after(*_DELIVERED), recorded_calls=2)
    assert _repeat_url(unsent, pages=_DELIVERED) == _DNS_REASON
    for changed in ({"request_ref": "3" * 64}, {"response_ref": "3" * 64}):
        with pytest.raises(AuditIntegrityError, match="neither a request nor a recorded refusal"):
            _repeat_url(unsent, pages=(replace(_DELIVERED[0], **changed), _DELIVERED[1]))


@pytest.mark.parametrize(
    "response", [{}, {"pagination_pages": []}, {"pagination_pages": "withheld"}, {"pagination_pages": [{"stop": "x"}]}]
)
def test_a_url_refusal_with_unreadable_pages_is_corrupt(response: Any) -> None:
    with pytest.raises(AuditIntegrityError, match="lacks its delivered pages"):
        _repeat_url(_unsent(_recorded({**_DNS_REASON, "response": response})))


def _row_reason(error: RetrievalNotSentError) -> TransformErrorReason:
    """The reason which the retrieval transform records for this failure."""
    return {
        "reason": "retrieval_failed",
        "error": str(error),
        "error_type": type(error).__name__,
        "cause": error.cause,
        "provider": "search",
    }


def _raised(error: RetrievalNotSentError, **changes: Any) -> NodeStateFailed:
    fields = {"exception": str(error), "exception_type": type(error).__name__, "context": error.to_audit_dict(), **changes}
    return _failed(canonical_json(ExecutionError(**fields).to_dict()))


_TOKEN = RetrievalNotSentError("no token", cause="token_unavailable", retryable=False)
_DNS = RetrievalNotSentError.from_refusal("no address", NetworkError("refused", kind="dns_timeout"))
_BLOCKED = RetrievalNotSentError.from_refusal("bad address", SSRFBlockedError("refused", kind="blocked_range"))


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (_TOKEN, _recorded(_row_reason(_TOKEN))),
        (_BLOCKED, _recorded(_row_reason(_BLOCKED))),
        (_DNS, _raised(_DNS)),
    ],
    ids=["token", "blocked", "dns"],
)
def test_a_recorded_search_failure_is_rebuilt_exactly(error: RetrievalNotSentError, state: NodeState) -> None:
    rebuilt = RetrievalNotSentError.from_source_row(_unsent(state))
    assert (str(rebuilt), rebuilt.cause, rebuilt.retryable) == (str(error), error.cause, error.retryable)


@pytest.mark.parametrize(
    "unsent",
    [
        _unsent(_failed(None)),
        _unsent(_recorded(_row_reason(_TOKEN)), recorded_calls=1),
        _unsent(_recorded(_row_reason(_DNS))),
        _unsent(_recorded({**_row_reason(_TOKEN), "reason": "api_error"})),
        _unsent(_recorded({**_row_reason(_TOKEN), "error_type": "RetrievalError"})),
        _unsent(_recorded({**_row_reason(_TOKEN), "cause": "malformed_url"})),
        _unsent(_recorded({"reason": "retrieval_failed", "error": "HTTP 400", "cause": "HTTP 400"})),
        _unsent(_raised(_TOKEN)),
        _unsent(_raised(_DNS, exception_type="RetrievalError")),
        _unsent(_raised(_DNS, context=None)),
        _unsent(_failed(canonical_json({"type": "RetrievalNotSentError", "context": {"cause": "dns_failed"}}))),
        _unsent(_raised(_DNS, context={"cause": "unknown"})),
        _unsent(NodeStateCompleted(**_IDENTITY, status=NodeStateStatus.COMPLETED, output_hash="0" * 64)),
    ],
    ids=[
        "no-error",
        "call-present",
        "unretried-dns",
        "other-reason",
        "other-type",
        "url-cause",
        "after-a-call",
        "retried-token",
        "other-exception",
        "no-context",
        "no-text",
        "unknown-cause",
        "completed",
    ],
)
def test_an_incomplete_or_contradictory_search_record_is_corrupt(unsent: SourceRequestNotSentError) -> None:
    with pytest.raises(AuditIntegrityError, match="neither a search request nor a recorded reason"):
        RetrievalNotSentError.from_source_row(unsent)


def _stopped(*pages: PageProvenance, **changes: Any) -> NodeStateFailed:
    reason: Any = {**page_time_limit_reason(), "response": {"pagination_pages": [page.to_audit() for page in pages]}, **changes}
    return _recorded(cast(TransformErrorReason, {key: value for key, value in reason.items() if value is not None}))


def _limit(state: NodeState, *, calls: int = 2, mode: RunMode = RunMode.REPLAY) -> tuple[PageTimeLimit, Mock]:
    session = Mock(spec=CallModeSession, mode=mode)
    session.source_node_state.return_value = state
    session.source_call_count.return_value = calls
    ctx: Any = SimpleNamespace(state_id="state", call_mode_session=session)
    return PageTimeLimit(5.0, clock=lambda: 1000.0, started=0.0, ctx=ctx), session


_MODES = pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])


@_MODES
@pytest.mark.parametrize(
    ("state", "reached"),
    [
        (_stopped(*_DELIVERED), True),
        (_stopped(*_DELIVERED, cause="body_size"), False),
        (_stopped(*_DELIVERED, cause="output_size"), False),
        (_stopped(*_DELIVERED, reason="api_error"), False),
        (_failed(None), False),
        (NodeStateCompleted(**_IDENTITY, status=NodeStateStatus.COMPLETED, output_hash="0" * 64), False),
    ],
    ids=["stopped", "body-size", "output-size", "other-reason", "no-error", "completed"],
)
def test_page_time_limit_follows_the_record_and_not_the_clock(state: NodeState, reached: bool, mode: RunMode) -> None:
    limit, session = _limit(state, mode=mode)
    assert not limit.reached(_DELIVERED[:1])
    assert limit.reached(_DELIVERED) is reached
    assert limit.remaining() == 5.0
    session.record_row_mismatch.assert_not_called()


@_MODES
@pytest.mark.parametrize("cause", [None, "other"])
def test_a_pagination_limit_must_say_which_one_it_was(cause: str | None, mode: RunMode) -> None:
    with pytest.raises(AuditIntegrityError, match="does not say which limit"):
        _limit(_stopped(*_DELIVERED, cause=cause), mode=mode)


@_MODES
def test_page_time_limit_waits_for_the_page_which_used_up_the_time(mode: RunMode) -> None:
    followed = (_DELIVERED[0], _page(2, "followed"))
    limit, session = _limit(_stopped(*followed), calls=3, mode=mode)
    assert not limit.reached(_DELIVERED)  # before the row follows page 2
    assert limit.reached(followed)
    session.record_row_mismatch.assert_not_called()


@pytest.mark.parametrize(
    "delivered",
    [
        (_DELIVERED[0], _page(2, "no_next")),
        (*_DELIVERED, _page(3, "not_followed")),
        (_DELIVERED[0], replace(_DELIVERED[1], response_ref="3" * 64)),
    ],
    ids=["other-stop", "more-pages", "other-content"],
)
def test_page_time_limit_which_differs_from_the_pages(delivered: tuple[PageProvenance, ...]) -> None:
    replay, _session = _limit(_stopped(*_DELIVERED))
    with pytest.raises(AuditIntegrityError, match="does not agree with the recorded pages"):
        replay.reached(delivered)

    verify, session = _limit(_stopped(*_DELIVERED), mode=RunMode.VERIFY)
    assert verify.reached(delivered)
    # The call of a changed page already holds that difference.
    changed_content = len(delivered) == 2 and delivered[-1].stop == "not_followed"
    assert session.record_row_mismatch.call_count == (0 if changed_content else 1)


@_MODES
@pytest.mark.parametrize(("stop", "calls"), [("not_followed", 1), ("not_followed", 3), ("followed", 2), ("followed", 4)])
def test_page_time_limit_needs_a_call_for_each_page(stop: str, calls: int, mode: RunMode) -> None:
    with pytest.raises(AuditIntegrityError, match="does not agree with the recorded requests"):
        _limit(_stopped(_DELIVERED[0], _page(2, stop)), calls=calls, mode=mode)


@pytest.mark.parametrize("response", [{}, {"pagination_pages": []}, {"pagination_pages": [{}]}])
def test_recorded_page_time_limit_without_its_pages_stops_the_run(response: Any) -> None:
    with pytest.raises(AuditIntegrityError, match="lacks its delivered pages"):
        _limit(_stopped(*_DELIVERED, response=response))
    with pytest.raises(AuditIntegrityError, match="does not agree with the recorded requests"):
        _limit(_stopped(*_DELIVERED, response=None), calls=0)


def test_live_page_time_limit_measures_the_time() -> None:
    now = 104.0
    ctx: Any = SimpleNamespace(state_id="state", call_mode_session=None)
    limit = PageTimeLimit(5.0, clock=lambda: now, started=100.0, ctx=ctx)
    assert (limit.reached(_DELIVERED), limit.remaining()) == (False, 1.0)
    now = 106.0
    assert (limit.reached(_DELIVERED), limit.remaining()) == (True, -1.0)
