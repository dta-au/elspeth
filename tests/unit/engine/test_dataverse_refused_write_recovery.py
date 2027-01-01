"""What a resume does with an existing record after its update failed.

Only ELSPETH's own record of the write attempts decides. The real client sends
the requests; the transport answers them.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from elspeth.contracts.audit import SinkEffectAttempt
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.sink_effect_http import SinkEffectHTTPEnvironment, SinkEffectHTTPPostRequest, SinkEffectHTTPPostResponse
from elspeth.contracts.sink_effect_timing import MemberCallTiming, record_member_call_timing
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptAction,
    SinkEffectAttemptState,
    SinkEffectCommitResult,
    SinkEffectReconcileKind,
    SinkEffectResponseLostCause,
    SinkEffectTargetUnavailableError,
)
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_attempt_results import decode_sink_effect_returned_result
from elspeth.core.landscape.execution.sink_effect_lifecycle import error_answers, response_lost_evidence
from elspeth.core.landscape.sink_effect_diagnostics import load_sink_effect_recovery_history
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionRequest, SinkEffectUnknownError
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClientError
from elspeth.plugins.sinks.dataverse import DataverseSink
from elspeth.plugins.sinks.power_automate import PowerAutomateSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import RecorderSetup
from tests.unit.engine.test_sink_effect_fresh_member import _EXPECTED_RECORD, _KEY, _ROW, _FlowPostFactory, _request, setup
from tests.unit.plugins.infrastructure.clients.test_dataverse_client import _make_ssrf_safe
from tests.unit.plugins.sinks import test_dataverse_sink as dataverse
from tests.unit.plugins.sinks import test_power_automate_sink as power_automate
from tests.unit.plugins.sources.test_dataverse_source import _client_secret_credential_factory

__all__ = ["setup"]

_CUT = "cut"
_STORED_THEN_CUT = "stored_then_cut"
_EARLIER = {"emailaddress1": _KEY, "fullname": "Earlier Name"}
_NEXT = f"{dataverse._ENV_URL}/api/data/v9.2/contacts?page=2"


class _Table(httpx.BaseTransport):
    """One Dataverse record; ``answers`` lists what the next PATCH requests get, and then they are stored."""

    def __init__(self, record: dict[str, str] | None) -> None:
        self.record = record
        self.answers: list[int | str | httpx.TransportError] = []
        self.lookup: httpx.Response | None = None
        self.pages: list[httpx.Response] = []
        self.gets: list[httpx.Request] = []
        self.sent = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.gets.append(request)
            if self.pages:
                return self.pages.pop(0)
            if self.lookup is not None:
                return self.lookup
            return httpx.Response(404) if self.record is None else httpx.Response(200, json=self.record)
        answer = self.answers.pop(0) if self.answers else 204
        if isinstance(answer, httpx.TransportError):
            raise answer
        self.sent += 1
        if answer in (204, _STORED_THEN_CUT):
            self.record = json.loads(request.content)
        if answer in (_CUT, _STORED_THEN_CUT):
            raise httpx.ReadTimeout("no answer")
        return httpx.Response(int(answer))


@pytest.fixture
def table() -> _Table:
    return _Table(dict(_EARLIER))


@pytest.fixture
def sink(setup: RecorderSetup, table: _Table, monkeypatch: pytest.MonkeyPatch) -> Iterator[DataverseSink]:
    sink = inject_write_failure(DataverseSink(dataverse._config()))
    with patch("azure.identity.ClientSecretCredential", new=_client_secret_credential_factory):
        sink.on_start(dataverse._make_lifecycle_context_double(run_id=setup.run_id))
    assert sink._client is not None
    sink._client._client.close()
    sink._client._client = httpx.Client(transport=table)
    monkeypatch.setattr(sink._client, "_validate_url_ssrf", _make_ssrf_safe)
    monkeypatch.setattr("elspeth.plugins.infrastructure.clients.dataverse.time", SimpleNamespace(sleep=lambda _seconds: None))
    yield sink
    sink.close()


def _coordinator(setup: RecorderSetup, **options: object) -> SinkEffectCoordinator:
    return SinkEffectCoordinator(
        factory=setup.factory, worker_id=setup.coordination_token.worker_id, coordination_token=setup.coordination_token, **options
    )


def _attempts(setup: RecorderSetup, action: SinkEffectAttemptAction) -> list[SinkEffectAttempt]:
    recorded = setup.factory.execution.sink_effects.get_attempts_for_run(setup.run_id)
    return [attempt for attempt in recorded if attempt.action is action]


def _write_fails(
    setup: RecorderSetup,
    sink: DataverseSink,
    request: SinkEffectExecutionRequest,
    table: _Table,
    *answers: int | str | httpx.TransportError,
) -> None:
    table.answers = list(answers)
    with pytest.raises(DataverseClientError):
        _coordinator(setup).execute(request, sink)
    assert table.answers == []


@pytest.mark.parametrize(
    "answers",
    [*((status,) for status in (400, 401, 403, 404, 409, 412, 413)), (429, 400)],
    ids=lambda answers: "-".join(map(str, answers)),
)
def test_a_refused_update_is_sent_again(setup: RecorderSetup, sink: DataverseSink, table: _Table, answers: tuple[int, ...]) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    _write_fails(setup, sink, request, table, *answers)
    (refused,) = _attempts(setup, SinkEffectAttemptAction.COMMIT)
    assert refused.state is SinkEffectAttemptState.RESPONSE_LOST
    assert refused.evidence_json == canonical_json({"cause": "error_answers", "classification": "response_lost", "statuses": answers})
    assert table.record == _EARLIER
    history = load_sink_effect_recovery_history(setup.db, refused.effect_id)
    assert history is not None
    assert "start a new run" not in history.operator_guidance

    _coordinator(setup).execute(request, sink)

    assert (table.sent, table.record) == (len(answers) + 1, _EXPECTED_RECORD)


@pytest.mark.parametrize(
    "attempts",
    [
        *(((status,),) for status in (408, 422, 425, 499, 500, 502, 504)),
        ((_CUT,),),
        # The client sends again by itself after a 503, inside one attempt.
        ((503, 400),),
    ],
    ids=str,
)
def test_an_update_that_may_have_been_applied_is_not_sent_again(
    setup: RecorderSetup, sink: DataverseSink, table: _Table, attempts: tuple[tuple[int | str, ...], ...]
) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    for answers in attempts:
        _write_fails(setup, sink, request, table, *answers)
    sent = table.sent

    with pytest.raises(SinkEffectUnknownError, match="person must check") as caught:
        _coordinator(setup).execute(request, sink)

    assert "start a new run" not in str(caught.value)
    assert (table.sent, table.record) == (sent, _EARLIER)
    (effect,) = setup.factory.execution.sink_effects.get_effects_for_run(setup.run_id)
    history = load_sink_effect_recovery_history(setup.db, effect.effect_id)
    assert history is not None
    assert "person must check" in history.operator_guidance
    assert history.operator_guidance.endswith("For a separate repair run, include only the rows you verified are missing.")
    assert "start a new run" not in history.operator_guidance


_NOT_SENT = '{"cause":"not_sent","classification":"response_lost"}'


def _is_sent_by_the_next_resume(setup: RecorderSetup, sink: DataverseSink, request: SinkEffectExecutionRequest, table: _Table) -> None:
    sent = table.sent
    assert table.record == _EARLIER
    _coordinator(setup).execute(request, sink)
    assert (table.sent, table.record) == (sent + 1, _EXPECTED_RECORD)


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
def test_an_update_without_a_connection_is_sent_by_the_next_resume(
    setup: RecorderSetup, sink: DataverseSink, table: _Table, failure: type[httpx.TransportError]
) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    _write_fails(setup, sink, request, table, failure("no connection"))
    # The next resume fails in the same way: two attempts, and neither sent anything.
    _write_fails(setup, sink, request, table, failure("no connection"))

    attempts = _attempts(setup, SinkEffectAttemptAction.COMMIT)
    assert [(attempt.state, attempt.evidence_json) for attempt in attempts] == [(SinkEffectAttemptState.RESPONSE_LOST, _NOT_SENT)] * 2
    assert [error_answers(attempt) for attempt in attempts] == [(), ()]
    assert table.sent == 0
    _is_sent_by_the_next_resume(setup, sink, request, table)


class _TokenFailure(Exception):
    """The sign-in library's own error."""


@pytest.mark.parametrize("step", ["get_auth_headers", "_validate_url_ssrf"], ids=["token", "address"])
@pytest.mark.parametrize("failure", [_TokenFailure, DataverseClientError, KeyboardInterrupt])
def test_an_update_that_failed_before_it_was_sent_is_sent_by_the_next_resume(
    setup: RecorderSetup,
    sink: DataverseSink,
    table: _Table,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    failure: type[BaseException],
) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    raised = DataverseClientError("not found", retryable=False) if failure is DataverseClientError else failure("not available")

    def fail(*_args: object) -> None:
        raise raised

    commit = sink.commit_member_effect

    def commit_during_the_outage(*args: Any) -> SinkEffectCommitResult:
        with monkeypatch.context() as outage:
            outage.setattr(sink._client, step, fail)
            return commit(*args)

    with monkeypatch.context() as patched:
        patched.setattr(sink, "commit_member_effect", commit_during_the_outage)
        with pytest.raises(failure):
            _coordinator(setup).execute(request, sink)

    (attempt,) = _attempts(setup, SinkEffectAttemptAction.COMMIT)
    assert (attempt.state, attempt.evidence_json) == (SinkEffectAttemptState.RESPONSE_LOST, _NOT_SENT)
    assert table.sent == 0
    _is_sent_by_the_next_resume(setup, sink, request, table)


def test_a_throttled_update_that_then_finds_no_connection_is_sent_by_the_next_resume(
    setup: RecorderSetup, sink: DataverseSink, table: _Table
) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    _write_fails(setup, sink, request, table, 429, httpx.ConnectError("no connection"))
    (attempt,) = _attempts(setup, SinkEffectAttemptAction.COMMIT)
    assert error_answers(attempt) == (429,)
    _is_sent_by_the_next_resume(setup, sink, request, table)


@pytest.mark.parametrize(
    "answers",
    [
        (503, httpx.ConnectError("no connection")),
        (httpx.WriteError("cut"),),
        (httpx.WriteTimeout("cut"),),
        (httpx.ReadError("cut"),),
        (httpx.ReadTimeout("cut"),),
        (httpx.RemoteProtocolError("closed"),),
    ],
    ids=lambda answers: "-".join(str(answer) if type(answer) is int else type(answer).__name__ for answer in answers),
)
def test_an_update_that_may_have_left_is_not_sent_again(
    setup: RecorderSetup, sink: DataverseSink, table: _Table, answers: tuple[int | httpx.TransportError, ...]
) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    _write_fails(setup, sink, request, table, *answers)
    sent = table.sent
    with pytest.raises(SinkEffectUnknownError):
        _coordinator(setup).execute(request, sink)
    assert (table.sent, table.record) == (sent, _EARLIER)


_UNHELPFUL = [
    pytest.param(302, b"", "HTTP 302", id="302"),
    pytest.param(400, b"{}", "HTTP 400; check the key and column names", id="400"),
    pytest.param(200, b"<html>", "HTTP 200 without a readable record", id="no_json"),
    pytest.param(200, b"", "HTTP 200 without a readable record", id="200_empty"),
    pytest.param(204, b"", "HTTP 204", id="204_empty"),
    pytest.param(205, b"", "HTTP 205", id="205_empty"),
]


@pytest.mark.parametrize(("status", "body", "named"), _UNHELPFUL)
@pytest.mark.parametrize("earlier", [None, httpx.ConnectError("no connection")], ids=["no_write", "write_not_sent"])
def test_a_lookup_that_says_nothing_about_an_unsent_row_is_repeated(
    setup: RecorderSetup,
    sink: DataverseSink,
    table: _Table,
    status: int,
    body: bytes,
    named: str,
    earlier: httpx.TransportError | None,
) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    if earlier is not None:
        _write_fails(setup, sink, request, table, earlier)
    for _ in range(2):
        table.lookup = httpx.Response(status, content=body)
        with pytest.raises(SinkEffectTargetUnavailableError) as told:
            _coordinator(setup).execute(request, sink)
        assert f"answered {named} (DataverseClientError). No row was written by this check." in str(told.value)
    assert table.sent == 0
    table.lookup = None
    _is_sent_by_the_next_resume(setup, sink, request, table)


@pytest.mark.parametrize("answer", [_CUT, 408, 502])
@pytest.mark.parametrize(("status", "body", "named"), _UNHELPFUL)
def test_a_lookup_that_says_nothing_about_a_sent_row_stays_unknown(
    setup: RecorderSetup, sink: DataverseSink, table: _Table, status: int, body: bytes, named: str, answer: int | str
) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    _write_fails(setup, sink, request, table, answer)
    table.lookup = httpx.Response(status, content=body)
    with pytest.raises(SinkEffectUnknownError):
        _coordinator(setup).execute(request, sink)
    table.lookup = None
    with pytest.raises(SinkEffectUnknownError):
        _coordinator(setup).execute(request, sink)
    assert (table.sent, table.record) == (1, _EARLIER)


def _json_page(body: bytes) -> httpx.Response:
    return httpx.Response(200, content=body, headers={"content-type": "application/json"})


def _lookup_page(*rows: dict[str, str], link: str | None = None) -> httpx.Response:
    return httpx.Response(200, json={"value": rows, **({"@odata.nextLink": link} if link else {})})


def test_paged_lookup_finds_applied_write_after_empty_page(setup: RecorderSetup, sink: DataverseSink, table: _Table) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    _write_fails(setup, sink, request, table, _STORED_THEN_CUT)
    assert table.record == _EXPECTED_RECORD
    assert (len(table.gets), table.sent) == (1, 1)
    table.pages = [_lookup_page(link=_NEXT), _lookup_page(table.record)]

    _coordinator(setup).execute(request, sink)

    assert (len(table.gets), table.sent) == (3, 1)
    assert table.gets[-1].url.params["page"] == "2"
    assert table.gets[-1].headers["prefer"] == table.gets[0].headers["prefer"]


def test_paged_lookup_is_missing_only_after_empty_last_page(setup: RecorderSetup, sink: DataverseSink, table: _Table) -> None:
    table.record = None
    table.pages = [_lookup_page(link=_NEXT), _lookup_page()]
    _coordinator(setup).execute(_request(setup, sink.name, dict(_ROW)), sink)

    assert (len(table.gets), table.sent) == (2, 1)
    (attempt,) = _attempts(setup, SinkEffectAttemptAction.RECONCILE)
    assert attempt.evidence_json is not None
    result = decode_sink_effect_returned_result(attempt.action, attempt.evidence_json)
    assert result.kind is SinkEffectReconcileKind.NOT_APPLIED
    assert result.evidence["classification"] == "missing"


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh", "uncertain"])
@pytest.mark.parametrize("reason", ["empty_limit", "repeated_link", "refused_link", "broken_link", "no_link", "continuation_404"])
def test_refused_paged_lookup_never_authorizes_a_write(
    setup: RecorderSetup, sink: DataverseSink, table: _Table, fresh: bool, reason: str
) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    if not fresh:
        _write_fails(setup, sink, request, table, _CUT)
    table.pages = {
        "empty_limit": [_lookup_page(link=f"{_NEXT}&step={i}") for i in range(3)],
        "repeated_link": [_lookup_page(link=_NEXT), _lookup_page(link=_NEXT)],
        "refused_link": [_lookup_page(link="/contacts?page=2")],
        "broken_link": [_json_page(b'{"value": [], "@odata.nextLink": "%s\\ud800"}' % _NEXT.encode())],  # half a character
        "no_link": [httpx.Response(200, json={"value": [], "@Microsoft.Dynamics.CRM.morerecords": True})],
        "continuation_404": [_lookup_page(link=_NEXT), httpx.Response(404)],
    }[reason]
    expected_gets = len(table.pages) + (0 if fresh else 1)
    with pytest.raises(SinkEffectTargetUnavailableError if fresh else SinkEffectUnknownError):
        _coordinator(setup).execute(request, sink)
    assert (len(table.gets), table.sent) == (expected_gets, 0 if fresh else 1)


def test_paged_lookup_with_one_record_per_page_is_ambiguous(setup: RecorderSetup, sink: DataverseSink, table: _Table) -> None:
    table.pages = [_lookup_page(_EXPECTED_RECORD, link=_NEXT), _lookup_page(_EARLIER)]
    with pytest.raises(SinkEffectUnknownError):
        _coordinator(setup).execute(_request(setup, sink.name, dict(_ROW)), sink)
    assert (len(table.gets), table.sent) == (2, 0)
    (attempt,) = _attempts(setup, SinkEffectAttemptAction.RECONCILE)
    assert attempt.evidence_json is not None
    result = decode_sink_effect_returned_result(attempt.action, attempt.evidence_json)
    assert result.evidence["classification"] == "ambiguous"


def test_two_records_for_an_unsent_row_stay_unknown(setup: RecorderSetup, sink: DataverseSink, table: _Table) -> None:
    table.lookup = httpx.Response(200, json={"value": [_EARLIER, _EARLIER]})
    with pytest.raises(SinkEffectUnknownError):
        _coordinator(setup).execute(_request(setup, sink.name, dict(_ROW)), sink)
    assert table.sent == 0


def test_a_client_that_reports_nothing_proves_nothing(
    setup: RecorderSetup, sink: DataverseSink, table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _request(setup, sink.name, dict(_ROW))

    def silent(*_args: object) -> None:
        raise RuntimeError("the write ended without a report")

    with monkeypatch.context() as patched:
        patched.setattr(sink, "commit_member_effect", silent)
        with pytest.raises(RuntimeError):
            _coordinator(setup).execute(request, sink)
    (attempt,) = _attempts(setup, SinkEffectAttemptAction.COMMIT)
    assert attempt.evidence_json == '{"classification":"response_lost"}'
    with pytest.raises(SinkEffectUnknownError):
        _coordinator(setup).execute(request, sink)
    assert (table.sent, table.record) == (0, _EARLIER)


@pytest.mark.parametrize(
    ("order", "sent"),
    [
        ((_CUT, 400), 2),
        ((400, _CUT), 2),
        ((_CUT, httpx.ConnectError("no connection")), 1),
        ((httpx.ConnectError("no connection"), _CUT), 1),
    ],
    ids=["cut_then_refused", "refused_then_cut", "cut_then_not_sent", "not_sent_then_cut"],
)
def test_one_attempt_without_an_answer_makes_the_row_uncertain(
    setup: RecorderSetup, sink: DataverseSink, table: _Table, order: tuple[int | str | httpx.TransportError, ...], sent: int
) -> None:
    """The record was missing at both lookups, so the row was tried twice. The write that was cut may still have arrived."""
    table.record = None
    request = _request(setup, sink.name, dict(_ROW))
    for answer in order:
        _write_fails(setup, sink, request, table, answer)
    table.record = dict(_EARLIER)

    with pytest.raises(SinkEffectUnknownError):
        _coordinator(setup).execute(request, sink)

    assert (table.sent, table.record) == (sent, _EARLIER)


@pytest.mark.parametrize("answer", [400, 503, _CUT])
def test_a_record_with_the_planned_values_is_never_sent_again(
    setup: RecorderSetup, sink: DataverseSink, table: _Table, answer: int | str
) -> None:
    request = _request(setup, sink.name, dict(_ROW))
    # A plain 503 is repeated until the wait budget is spent; a 500 ends the attempt.
    _write_fails(setup, sink, request, table, *((503, 500) if answer == 503 else (answer,)))
    sent = table.sent
    table.record = dict(_EXPECTED_RECORD)

    _coordinator(setup).execute(request, sink)

    assert table.sent == sent
    last = _attempts(setup, SinkEffectAttemptAction.RECONCILE)[-1]
    assert last.evidence_json is not None
    verdict = decode_sink_effect_returned_result(last.action, last.evidence_json)
    assert verdict.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR


def _refused_attempt(setup: RecorderSetup, sink: DataverseSink, table: _Table) -> SinkEffectAttempt:
    _write_fails(setup, sink, _request(setup, sink.name, dict(_ROW)), table, 429, 400)
    (attempt,) = _attempts(setup, SinkEffectAttemptAction.COMMIT)
    return attempt


@pytest.mark.parametrize(
    "stored",
    [
        {"cause": "error_answers", "classification": "response_lost", "statuses": []},
        {"cause": "error_answers", "classification": "response_lost", "statuses": 400},
        {"cause": "error_answers", "classification": "response_lost", "statuses": ["400"]},
        {"cause": "error_answers", "classification": "response_lost", "statuses": [True]},
        {"cause": "error_answers", "classification": "response_lost", "statuses": [400, None]},
        {"cause": "error_answers", "classification": "response_lost", "statuses": [204]},
        {"cause": "error_answers", "classification": "response_lost"},
        {"cause": "error_answers", "classification": "response_lost", "note": "", "statuses": [400]},
        {"cause": "answered", "classification": "response_lost", "statuses": [400]},
        {"cause": "result_refused", "classification": "response_lost", "statuses": [400]},
        {"cause": "result_refused", "classification": "response_lost", "refusal_type": ["ValueError"]},
        {"cause": "unrecorded", "classification": "response_lost"},
        {"cause": "not_sent", "classification": "response_lost", "statuses": []},
        {"cause": "not_sent", "classification": "response_lost", "note": ""},
        {"cause": "not_sent"},
        {"classification": "returned"},
        {},
    ],
    ids=str,
)
def test_damaged_or_unknown_evidence_is_refused(
    setup: RecorderSetup, sink: DataverseSink, table: _Table, stored: dict[str, object]
) -> None:
    attempt = _refused_attempt(setup, sink, table)
    assert error_answers(attempt) == (429, 400)

    with pytest.raises(LandscapeRecordError, match="malformed"):
        error_answers(replace(attempt, evidence_json=canonical_json(stored), evidence_hash=stable_hash(stored)))


def test_evidence_that_is_not_its_own_exact_text_is_refused(setup: RecorderSetup, sink: DataverseSink, table: _Table) -> None:
    attempt = _refused_attempt(setup, sink, table)
    assert attempt.evidence_json is not None
    with pytest.raises(LandscapeRecordError, match="malformed"):
        error_answers(replace(attempt, evidence_json=attempt.evidence_json.replace("429", "400")))
    with pytest.raises(LandscapeRecordError, match="malformed"):
        error_answers(replace(attempt, evidence_json=attempt.evidence_json.replace(",", ", ")))
    with pytest.raises(LandscapeRecordError, match="no evidence"):
        error_answers(replace(attempt, evidence_json=None, evidence_hash=None))
    with pytest.raises(AuditIntegrityError):
        error_answers(replace(attempt, evidence_json="{", evidence_hash=stable_hash("{")))


def test_only_an_attempt_that_ended_can_hold_answers(setup: RecorderSetup, sink: DataverseSink, table: _Table) -> None:
    attempt = _refused_attempt(setup, sink, table)
    open_attempt = replace(
        attempt, state=SinkEffectAttemptState.INTENT, evidence_json=None, evidence_hash=None, completed_at=None, latency_ms=None
    )
    assert error_answers(open_attempt) is None
    for evidence in (
        response_lost_evidence(SinkEffectResponseLostCause.UNRECORDED, None),
        response_lost_evidence(SinkEffectResponseLostCause.RESULT_REFUSED, "ValueError"),
    ):
        assert error_answers(replace(attempt, evidence_json=canonical_json(evidence), evidence_hash=stable_hash(evidence))) is None


@pytest.mark.parametrize("statuses", [(), (None,), (400, None), (204,), (302, 400)], ids=str)
def test_error_answers_are_recorded_only_when_every_send_has_one(statuses: tuple[int | None, ...]) -> None:
    with pytest.raises(ValueError, match="every send"):
        response_lost_evidence(SinkEffectResponseLostCause.ERROR_ANSWERS, None, statuses)


@pytest.mark.parametrize("statuses", [(None,), (429,), (204,)], ids=str)
def test_not_sent_is_recorded_only_without_any_send(statuses: tuple[int | None, ...]) -> None:
    with pytest.raises(ValueError, match="no send"):
        response_lost_evidence(SinkEffectResponseLostCause.NOT_SENT, None, statuses)


@pytest.mark.parametrize("timing", [None, MemberCallTiming()], ids=["no_measurement", "no_report"])
def test_not_sent_is_recorded_only_with_the_clients_own_report(
    setup: RecorderSetup, sink: DataverseSink, table: _Table, timing: MemberCallTiming | None
) -> None:
    attempt = _refused_attempt(setup, sink, table)
    with pytest.raises(ValueError, match="reported"):
        setup.factory.execution.sink_effects.mark_response_lost(
            attempt.attempt_id,
            coordination_token=setup.coordination_token,
            cause=SinkEffectResponseLostCause.NOT_SENT,
            member_timing=timing,
        )


class _RefusingFlow(power_automate._Flow):
    """The flow acts first and answers 400 afterwards."""

    def post_json(self, request: SinkEffectHTTPPostRequest) -> SinkEffectHTTPPostResponse:
        answer = super().post_json(request)
        if self.requests[-1]["operation"] == "write":
            record_member_call_timing(latency_ms=1.0, limiter_wait_ms=None, status_code=400)
            raise RuntimeError("the flow answered 400")
        return answer


def test_a_refusal_by_a_power_automate_flow_proves_nothing(setup: RecorderSetup) -> None:
    sink = inject_write_failure(PowerAutomateSink(power_automate._config()))
    request = _request(setup, sink.name, {"record_id": "one", "result": "approved"})
    flow = _RefusingFlow()
    http = {
        "http_post_factory": _FlowPostFactory(flow, stable_hash(sink.config)),
        "http_environment": SinkEffectHTTPEnvironment(lambda _event: None),
    }
    with pytest.raises(RuntimeError, match="answered 400"):
        _coordinator(setup, **http).execute(request, sink)

    (attempt,) = _attempts(setup, SinkEffectAttemptAction.COMMIT)
    assert attempt.evidence_json == '{"classification":"response_lost"}'

    _coordinator(setup, **http).execute(request, sink)

    assert [body["operation"] for body in flow.requests] == ["status", "write", "status"]
