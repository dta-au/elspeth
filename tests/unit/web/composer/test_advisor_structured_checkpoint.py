"""Structured advisor replies through the checkpoint, persistence and call boundary."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace as dataclass_replace
from types import SimpleNamespace

import pytest
import structlog
from sqlalchemy import select

from elspeth.web.composer import advisor_checkpoint as advisor_checkpoint_module
from elspeth.web.composer import provider_gateway
from elspeth.web.composer import service as service_module
from elspeth.web.composer.advisor_checkpoint import _AdvisorCheckpointComposeDeadlineExpired
from elspeth.web.composer.audit import BufferingRecorder, ComposerLLMCallStatus
from elspeth.web.composer.prompt_guard import prompt_guard_user_scope
from elspeth.web.composer.provider_quota import ProviderCallCustody
from elspeth.web.sessions.models import chat_messages_table, quota_provider_attempts_table
from tests.unit.web.composer import test_advisor_checkpoint as checkpoint_fixtures
from tests.unit.web.composer.test_advisor_checkpoint import (
    _AsyncRecorder,
    _fenced_session,
)

make_service = checkpoint_fixtures.make_service
physical_advisor = checkpoint_fixtures.physical_advisor
simple_state = checkpoint_fixtures.simple_state

# Each advisor attempt's window in the quota-admission conformance test. The
# first attempt in a fresh process under branch coverage measured about 0.43 s
# to reach dispatch (0.014 s without coverage), so a 0.2 s window cut it before
# admission. 3 s leaves about 7x that, and stays below the fixture's 60 s
# advisor timeout so the window, not that timeout, still cuts a blocked
# admission.
_ATTEMPT_WINDOW_SECONDS = 3.0
# Bounds the whole checkpoint call in that test: above two attempt windows,
# below the 60 s advisor timeout, so a checkpoint that stopped honouring its
# deadline fails here instead of passing once that timeout cuts each attempt.
_HANG_GUARD_SECONDS = 30.0


@pytest.mark.asyncio
@pytest.mark.parametrize("retryable", [False, True])
async def test_unavailable_public_detail_does_not_invent_a_retry(make_service, simple_state, retryable):
    import httpx
    from litellm.exceptions import ServiceUnavailableError
    from openai import APITimeoutError

    service = make_service()
    failure = (
        ServiceUnavailableError(message="private-provider-marker", llm_provider="test", model="test/advisor")
        if retryable
        else APITimeoutError(request=httpx.Request("POST", "https://example.test"))
    )
    physical_calls = 0

    async def fail(*args, on_provider_dispatch=None, **kwargs):
        nonlocal physical_calls
        physical_calls += 1
        if on_provider_dispatch is not None:
            on_provider_dispatch()
        raise failure

    service._advisor_checkpoint._call_advisor_with_audit = fail
    verdict = await service._advisor_checkpoint._run_advisor_checkpoint(
        phase="end", state=simple_state, recorder=None, **_fenced_session(service)
    )
    expected_attempts = 2 if retryable else 1
    assert physical_calls == expected_attempts
    assert verdict.failure_class == "unavailable"
    assert verdict.findings_text == "advisor model was unavailable"
    record = service._sessions_service.add_message.calls[0].kwargs["tool_calls"][0]["pass"]
    assert record["provider_attempts"] == expected_attempts
    assert "private-provider-marker" not in repr(verdict)


@pytest.mark.asyncio
async def test_nonretryable_provider_failure_does_not_invent_a_format_retry(make_service, simple_state):
    from litellm.exceptions import BadGatewayError

    from elspeth.web.composer.advisor_policy import advisor_signoff_blocked_wording

    service = make_service()
    physical_calls = 0

    async def fail(*args, on_provider_dispatch=None, **kwargs):
        nonlocal physical_calls
        physical_calls += 1
        if on_provider_dispatch is not None:
            on_provider_dispatch()
        raise BadGatewayError(message="private-malformed-marker", llm_provider="test", model="test/advisor")

    service._advisor_checkpoint._call_advisor_with_audit = fail
    verdict = await service._advisor_checkpoint._run_advisor_checkpoint(
        phase="end", state=simple_state, recorder=None, **_fenced_session(service)
    )
    assert physical_calls == 1
    assert verdict.failure_class == "unavailable"
    record = service._sessions_service.add_message.calls[0].kwargs["tool_calls"][0]["pass"]
    assert record["provider_attempts"] == 1
    assert record["format_reprompt_sent"] is False
    detail, suggestion = advisor_signoff_blocked_wording(draft_has_content=True, reason="unavailable", findings=verdict.findings_text)
    assert "after a format retry" not in suggestion
    assert "private-malformed-marker" not in detail + suggestion


def _reply(**changes: object) -> str:
    fields: dict[str, object] = {
        "verdict": "FLAGGED",
        "category": "prompt_defect",
        "steps": ["rate", "unknown", "rate"],
        "findings": "TECHNICAL_CANARY: rate needs page content.",
        "note": "USER_CANARY: repair rate at https://example.org/help or contact person@example.org.",
    }
    fields.update(changes)
    return json.dumps(fields)


@pytest.mark.asyncio
async def test_end_checkpoint_retries_clean_content_with_tool_calls(make_service, simple_state, monkeypatch):
    service = make_service()
    replies = iter(
        [
            (_reply(verdict="CLEAN", steps=[], findings="", note=None, publication_verdict="ADMIT"), [object()]),
            (_reply(publication_verdict="WITHHOLD"), None),
        ]
    )

    async def complete(*, on_provider_dispatch=None, **_kwargs):
        if on_provider_dispatch is not None:
            on_provider_dispatch()
        content, tool_calls = next(replies)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tool_calls))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            model="test-advisor",
        )

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", complete)
    recorder = BufferingRecorder()
    verdict = await service._advisor_checkpoint._run_advisor_checkpoint(
        phase="end", state=simple_state, recorder=recorder, **_fenced_session(service, review_state=simple_state)
    )

    assert verdict.ok and verdict.blocking
    assert [call.status for call in recorder.llm_calls] == [
        ComposerLLMCallStatus.MALFORMED_RESPONSE,
        ComposerLLMCallStatus.SUCCESS,
    ]
    record = service._sessions_service.add_message.calls[0].kwargs["tool_calls"][0]["pass"]
    assert record["provider_attempts"] == 2
    assert record["verdict"] == "flagged"


@pytest.mark.asyncio
async def test_excessively_nested_json_exhausts_checkpoint_retry_as_malformed(make_service, simple_state):
    service = make_service()
    nested_json = "[" * 10_000 + "0" + "]" * 10_000
    service._advisor_checkpoint._call_advisor_with_audit = _AsyncRecorder(return_value=(nested_json, {}))

    verdict = await service._advisor_checkpoint._run_advisor_checkpoint(
        phase="end", state=simple_state, recorder=None, **_fenced_session(service)
    )

    assert not verdict.ok
    assert verdict.failure_class == "malformed"
    record = service._sessions_service.add_message.calls[0].kwargs["tool_calls"][0]["pass"]
    assert record["verdict"] == "malformed"
    assert record["provider_attempts"] == 2
    assert record["first_attempt_schema_valid"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["early", "end"])
async def test_structured_reply_records_counts_before_any_terminal_publication(make_service, simple_state, phase):
    service = make_service()
    publication_fields = {"publication_verdict": "WITHHOLD"} if phase == "end" else {}
    service._advisor_checkpoint._call_advisor_with_audit = _AsyncRecorder(return_value=(_reply(**publication_fields), {}))
    fenced = _fenced_session(service, review_state=simple_state if phase == "end" else None)
    with structlog.testing.capture_logs() as events:
        verdict = await service._advisor_checkpoint._run_advisor_checkpoint(phase=phase, state=simple_state, recorder=None, **fenced)
    assert verdict.findings_text == "TECHNICAL_CANARY: rate needs page content."
    assert verdict.ok and verdict.blocking
    assert verdict.note is not None and "USER_CANARY" in verdict.note
    assert "https://" not in verdict.note and "person@example.org" not in verdict.note
    record = service._sessions_service.add_message.calls[0].kwargs["tool_calls"][0]["pass"]
    expected = {
        "provider_attempts": 1,
        "first_attempt_schema_valid": True,
        "first_attempt_accepted": True,
        "format_reprompt_sent": False,
        "step_ids_offered": 3,
        "step_ids_kept": 1,
        "note_present": True,
        "url_redactions": 1,
        "email_redactions": 1,
    }
    event = next(item for item in events if item["event"] == "composer.advisor_checkpoint_pass")
    for field, value in expected.items():
        assert record[field] == value
        assert event[field] == value
    assert "TECHNICAL_CANARY" not in repr(record)
    assert service._advisor_checkpoint._call_advisor_with_audit.calls[0].kwargs["structured_output"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second", "schema", "accepted", "reprompt", "final_ok", "failure"),
    [
        (TimeoutError(), _reply(), None, None, False, True, "none"),
        ("not json", _reply(), False, False, True, True, "none"),
        (_reply(findings="  "), _reply(), True, False, True, True, "none"),
        ("not json", TimeoutError(), False, False, True, False, "unavailable"),
        ("not json", "still not json", False, False, True, False, "malformed"),
    ],
)
async def test_first_attempt_and_retry_conformance(
    make_service, simple_state, first, second, schema, accepted, reprompt, final_ok, failure
):
    service = make_service()
    replies = iter([first, second])

    def complete(*args, **kwargs):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply, {}

    service._advisor_checkpoint._call_advisor_with_audit = _AsyncRecorder(side_effect=complete)
    fenced = _fenced_session(service)
    verdict = await service._advisor_checkpoint._run_advisor_checkpoint(phase="early", state=simple_state, recorder=None, **fenced)
    assert verdict.ok is final_ok
    assert verdict.failure_class == failure
    record = service._sessions_service.add_message.calls[0].kwargs["tool_calls"][0]["pass"]
    assert "provider_attempts" in record
    assert record["provider_attempts"] == 2
    assert record["first_attempt_schema_valid"] is schema
    assert record["first_attempt_accepted"] is accepted
    assert record["format_reprompt_sent"] is reprompt
    assert record["step_ids_offered"] == (3 if final_ok else None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rejected", "schema_valid"),
    [
        ("PROVIDER_REJECTION_CANARY: not JSON", False),
        (_reply(note=False, findings="PROVIDER_REJECTION_CANARY"), False),
        (_reply(verdict="CLEAN", steps=[], note="PROVIDER_REJECTION_CANARY"), True),
        (_reply(verdict="CLEAN", steps=["PROVIDER_REJECTION_CANARY"], note=None), True),
        (_reply(findings="  ", note="PROVIDER_REJECTION_CANARY"), True),
    ],
    ids=["invalid-json", "invalid-field-type", "clean-note", "clean-steps", "flagged-blank-findings"],
)
async def test_retry_wording_distinguishes_schema_from_contract_violation(make_service, simple_state, rejected, schema_valid):
    service = make_service()
    replies = iter([rejected, _reply(verdict="CLEAN", steps=[], findings="", note=None)])
    service._advisor_checkpoint._call_advisor_with_audit = _AsyncRecorder(side_effect=lambda *args, **kwargs: (next(replies), {}))
    fenced = _fenced_session(service)

    verdict = await service._advisor_checkpoint._run_advisor_checkpoint(phase="early", state=simple_state, recorder=None, **fenced)

    assert verdict.ok and not verdict.blocking
    first, retry = service._advisor_checkpoint._call_advisor_with_audit.calls
    schema_reprompt = (
        "The previous reply did not satisfy the checkpoint schema. Return only the required JSON object, "
        "following the output contract in the system instructions."
    )
    contract_reprompt = (
        "The previous reply satisfied the checkpoint schema but violated the output contract. "
        "For CLEAN, steps must be empty and note must be null; FLAGGED requires non-empty, non-whitespace findings. "
        "Return only the required JSON object, following the output contract in the system instructions."
    )
    expected = contract_reprompt if schema_valid else schema_reprompt
    assert retry.args[0] == dataclass_replace(first.args[0], problem_summary=f"{first.args[0].problem_summary} {expected}")
    assert "PROVIDER_REJECTION_CANARY" not in repr(retry.args[0])
    record = service._sessions_service.add_message.calls[0].kwargs["tool_calls"][0]["pass"]
    assert record["provider_attempts"] == 2
    assert record["first_attempt_schema_valid"] is schema_valid
    assert record["first_attempt_accepted"] is False
    assert record["format_reprompt_sent"] is True


@pytest.mark.asyncio
async def test_deadline_before_format_retry_does_not_record_unsent_reprompt(make_service, simple_state, monkeypatch):
    service = make_service()
    clock = iter([1.0, 3.0])
    # Keep the event loop's actual clock untouched: only the checkpoint reads this view.
    loop_view = SimpleNamespace(time=lambda: next(clock))
    monkeypatch.setattr(service_module.asyncio, "get_running_loop", lambda: loop_view)
    service._advisor_checkpoint._call_advisor_with_audit = _AsyncRecorder(return_value=("invalid JSON", {}))
    fenced = _fenced_session(service)
    verdict = await service._advisor_checkpoint._run_advisor_checkpoint(
        phase="early", state=simple_state, recorder=None, deadline=2.0, **fenced
    )
    assert verdict.failure_class == "malformed"
    record = service._sessions_service.add_message.calls[0].kwargs["tool_calls"][0]["pass"]
    assert "provider_attempts" in record
    assert record["provider_attempts"] == 1
    assert record["first_attempt_schema_valid"] is False
    assert record["format_reprompt_sent"] is False
    assert record["note_present"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "schema", "reprompt"), [("", False, True), ("  ", False, True), (None, None, False), ([], None, False)]
)
async def test_empty_text_is_distinct_from_absent_text_at_real_call_boundary(
    make_service, simple_state, monkeypatch, content, schema, reprompt
):
    service = make_service()
    replies = iter([content, _reply(verdict="CLEAN", steps=[], findings="", note=None)])

    async def complete(*, on_provider_dispatch=None, **kwargs):
        if on_provider_dispatch is not None:
            on_provider_dispatch()
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=next(replies), tool_calls=None))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            model="test-advisor",
        )

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", complete)
    fenced = _fenced_session(service)
    verdict = await service._advisor_checkpoint._run_advisor_checkpoint(phase="early", state=simple_state, recorder=None, **fenced)
    assert verdict.ok and not verdict.blocking
    record = service._sessions_service.add_message.calls[0].kwargs["tool_calls"][0]["pass"]
    assert "provider_attempts" in record
    assert record["first_attempt_schema_valid"] is schema
    assert record["first_attempt_accepted"] is (False if schema is False else None)
    assert record["format_reprompt_sent"] is reprompt
    assert record["provider_attempts"] == 2
    assert record["note_present"] is False
    assert record["step_ids_offered"] == record["step_ids_kept"] == 0


@pytest.mark.asyncio
async def test_initial_deadline_does_not_create_pass(make_service, simple_state):
    service = make_service()
    service._advisor_checkpoint._call_advisor_with_audit = _AsyncRecorder(return_value=(_reply(), {}))
    fenced = _fenced_session(service)
    with pytest.raises(_AdvisorCheckpointComposeDeadlineExpired):
        await service._advisor_checkpoint._run_advisor_checkpoint(
            phase="early", state=simple_state, recorder=None, deadline=asyncio.get_running_loop().time() - 1, **fenced
        )
    service._advisor_checkpoint._call_advisor_with_audit.assert_not_awaited()
    service._sessions_service.add_message.assert_not_awaited()


@pytest.mark.parametrize(
    "invalid",
    [
        "not json",
        "CLEAN",
        "null",
        "[]",
        '{"verdict":"CLEAN"}',
        _reply(extra="forbidden"),
        _reply(verdict="unknown"),
        _reply(category="unknown"),
        _reply(steps="rate"),
        _reply(steps=[1]),
        _reply(findings=1),
        _reply(note=False),
        _reply(verdict="CLEAN", steps=[], note="not allowed"),
        _reply(verdict="CLEAN", steps=["rate"], note=None),
        _reply(findings=""),
        _reply(findings=" \t\n"),
        _reply().replace('"verdict": "FLAGGED"', '"verdict": "FLAGGED", "verdict": "CLEAN"'),
        _reply().replace('"verdict": "FLAGGED"', '"verdict": "CLEAN", "verdict": "FLAGGED"'),
        _reply().replace('"category": "prompt_defect"', '"category": "other", "category": "prompt_defect"'),
        _reply(findings=float("nan")),
        _reply(findings=float("inf")),
        _reply(findings="\ud800"),
        _reply(note="\udfff"),
        _reply(steps=["\ud800"]),
    ],
)
@pytest.mark.asyncio
async def test_every_invalid_contract_uses_format_retry_then_malformed(make_service, simple_state, invalid):
    service = make_service()
    service._advisor_checkpoint._call_advisor_with_audit = _AsyncRecorder(return_value=(invalid, {}))
    verdict = await service._advisor_checkpoint._run_advisor_checkpoint(phase="early", state=simple_state, recorder=None, session_id=None)
    assert verdict.ok is False
    assert verdict.failure_class == "malformed"
    assert service._advisor_checkpoint._call_advisor_with_audit.await_count == 2
    first, retry = service._advisor_checkpoint._call_advisor_with_audit.calls
    from elspeth.web.composer import advisor_policy

    reprompts = (advisor_policy._ADVISOR_VERDICT_FORMAT_REPROMPT, advisor_policy._ADVISOR_VERDICT_CONTRACT_REPROMPT)
    assert all(reprompt not in first.args[0].problem_summary for reprompt in reprompts)
    assert sum(reprompt in retry.args[0].problem_summary for reprompt in reprompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_verdict", ["CLEAN", "FLAGGED"])
async def test_ordinary_input_uses_guarded_provider_verdict(make_service, simple_state, physical_advisor, monkeypatch, provider_verdict):
    import litellm

    service = make_service()
    request = "Review the supplied pipeline evidence."
    fenced = physical_advisor.bind(service, review_state=simple_state, request=request)
    clean = provider_verdict == "CLEAN"
    content = (
        _reply(verdict="CLEAN", steps=[], findings="", note=None, publication_verdict="ADMIT")
        if clean
        else _reply(publication_verdict="WITHHOLD")
    )
    physical_calls = 0

    async def complete(**kwargs):
        nonlocal physical_calls
        physical_calls += 1
        assert physical_calls == 1
        assert kwargs["response_format"]["type"] == "json_schema"
        assert request in kwargs["messages"][1]["content"]
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=None))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            model="test-advisor",
        )

    monkeypatch.setattr(litellm, "acompletion", complete)
    recorder = BufferingRecorder()
    with prompt_guard_user_scope(request):
        verdict = await service._advisor_checkpoint._run_advisor_checkpoint(
            phase="end", state=simple_state, recorder=recorder, user_message=request, **fenced
        )

    assert verdict.ok
    assert verdict.blocking is (not clean)
    assert verdict.findings_backend_authored is False
    assert verdict.publication_verdict == ("ADMIT" if clean else "WITHHOLD")
    assert physical_calls == len(recorder.llm_calls) == 1
    assert recorder.llm_calls[0].status is ComposerLLMCallStatus.SUCCESS
    with physical_advisor.engine.connect() as connection:
        rows = connection.execute(select(chat_messages_table)).all()
        attempts = connection.execute(select(quota_provider_attempts_table)).all()
    envelopes = [envelope for row in rows for envelope in row.tool_calls]
    checks = [envelope["check"] for envelope in envelopes if envelope["_kind"] == "prompt_guard_audit"]
    records = [envelope["pass"] for envelope in envelopes if envelope["_kind"] == "advisor_checkpoint_pass_audit"]
    assert len(checks) == len(records) == len(attempts) == 1
    assert checks[0]["role"] == "advisor"
    assert checks[0]["disposition"] == "debug_bypass"
    assert checks[0]["reason"] == "guard_not_configured"
    assert checks[0]["operation_id"] == physical_advisor.context.fence.operation_id
    assert request not in json.dumps(checks)
    assert attempts[0].attempt_id == recorder.llm_calls[0].call_id
    assert attempts[0].settled_at is not None and attempts[0].ledger_entry_id is not None
    record = records[0]
    assert record == service._sessions_service.add_message.await_args_list[0].kwargs["tool_calls"][0]["pass"]
    assert record["source"] == "model"
    assert record["verdict"] == provider_verdict.lower()
    assert record["provider_attempts"] == 1
    assert record["first_attempt_schema_valid"] is True
    assert record["first_attempt_accepted"] is True
    assert record["format_reprompt_sent"] is False
    assert record["step_ids_offered"] == (0 if clean else 3)
    assert record["step_ids_kept"] == (0 if clean else 1)
    assert record["note_present"] is (not clean)
    assert record["url_redactions"] == record["email_redactions"] == (0 if clean else 1)
    assert "TECHNICAL_CANARY" not in json.dumps(record)
    physical_advisor.coordinator.assert_completed()


@pytest.mark.asyncio
async def test_rejected_attempt_does_not_contribute_final_counts(make_service, simple_state):
    service = make_service()
    replies = iter([_reply(findings=""), _reply(verdict="CLEAN", steps=[], findings="", note=None)])
    service._advisor_checkpoint._call_advisor_with_audit = _AsyncRecorder(side_effect=lambda *args, **kwargs: (next(replies), {}))
    fenced = _fenced_session(service)
    verdict = await service._advisor_checkpoint._run_advisor_checkpoint(phase="early", state=simple_state, recorder=None, **fenced)
    assert verdict.ok and not verdict.blocking
    record = service._sessions_service.add_message.calls[0].kwargs["tool_calls"][0]["pass"]
    assert record["first_attempt_schema_valid"] is True
    assert record["first_attempt_accepted"] is False
    assert record["note_present"] is False
    for field in ("step_ids_offered", "step_ids_kept", "url_redactions", "email_redactions"):
        assert record[field] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["clean", "blocked-first", "blocked-retry", "admission-timeout-then-clean"])
async def test_conformance_counts_only_physical_dispatch_after_quota_admission(
    make_service, simple_state, physical_advisor, monkeypatch, scenario
):
    import litellm

    service = make_service()
    fenced = physical_advisor.bind(service)
    attempts = 0
    admissions = 0
    physical_calls = 0
    original_admit = ProviderCallCustody.admit
    original_gateway = provider_gateway._litellm_acompletion

    async def gateway(**kwargs):
        nonlocal attempts
        attempts += 1
        return await original_gateway(**kwargs)

    async def admission(custody: ProviderCallCustody, *, model: str) -> None:
        nonlocal admissions
        assert model == service._settings.composer_advisor_model
        admissions += 1
        if scenario == "admission-timeout-then-clean" and admissions == 1:
            raise TimeoutError("quota admission timed out before dispatch")
        if scenario == "blocked-first" or (scenario == "blocked-retry" and admissions == 2):
            await asyncio.Event().wait()
        await original_admit(custody, model=model)

    async def complete(**kwargs):
        nonlocal physical_calls
        physical_calls += 1
        assert "on_provider_dispatch" not in kwargs
        content = "not JSON" if scenario == "blocked-retry" else _reply(verdict="CLEAN", steps=[], findings="", note=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=None))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            model="test-advisor",
        )

    monkeypatch.setattr(ProviderCallCustody, "admit", admission)
    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", gateway)
    monkeypatch.setattr(litellm, "acompletion", complete)
    # Keep each attempt's admission timeout independent of earlier work.
    monkeypatch.setattr(advisor_checkpoint_module, "_compose_deadline_time", lambda: 0.0)
    with structlog.testing.capture_logs() as events, prompt_guard_user_scope(""):
        async with asyncio.timeout(_HANG_GUARD_SECONDS):
            verdict = await service._advisor_checkpoint._run_advisor_checkpoint(
                phase="early",
                state=simple_state,
                recorder=None,
                deadline=_ATTEMPT_WINDOW_SECONDS,
                **fenced,
            )
    # Every attempt that started reached its admission: none was cut before it,
    # so each scenario's admission outcome is the one it scripted.
    expected_attempts = 1 if scenario == "clean" else 2
    assert (attempts, admissions) == (expected_attempts, expected_attempts)
    expected_calls = 0 if scenario == "blocked-first" else 1
    assert physical_calls == expected_calls
    record = service._sessions_service.add_message.await_args_list[0].kwargs["tool_calls"][0]["pass"]
    event = next(item for item in events if item["event"] == "composer.advisor_checkpoint_pass")
    for facts in (record, event):
        assert facts["provider_attempts"] == expected_calls
        assert facts["format_reprompt_sent"] is False
        first_valid = None if scenario == "blocked-first" else scenario != "blocked-retry"
        assert facts["first_attempt_schema_valid"] is first_valid
        assert facts["first_attempt_accepted"] is first_valid
    if scenario == "blocked-first":
        assert verdict.failure_class == "unavailable"
        assert record["note_present"] is None
    elif scenario == "blocked-retry":
        # The retry never reached the provider, so the malformed reply that did stays the outcome.
        assert verdict.failure_class == "malformed"
        assert record["note_present"] is None
    else:
        assert verdict.ok and not verdict.blocking
        assert record["note_present"] is False
