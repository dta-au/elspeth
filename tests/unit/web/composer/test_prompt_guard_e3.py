"""Prompt guard calls carry the check prompt and bounded recent request text."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable
from typing import Any

import httpx
import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.prompt_guard import (
    PromptGuardCall,
    PromptGuardCallPlan,
    PromptGuardCallResult,
    PromptGuardDecision,
    PromptGuardReason,
    PromptGuardRequest,
)
from elspeth.web.composer import prompt_guard
from elspeth.web.composer.prompt_guard import PromptGuardMount, PromptGuardRefused, enforce_prompt_guard
from elspeth.web.composer.prompt_guard_clients import AzurePromptGuardClient
from elspeth.web.composer.provider_quota import ProviderCallCustody, ProviderInvocationFamily, ProviderInvocationOwner
from elspeth.web.prompt_guard_config import PromptGuardSettings
from tests.helpers.prompt_guard_audit import assert_prompt_guard_check_shape
from tests.helpers.prompt_guard_shield import _check, _event, _last_check, _markers, _Shield


@pytest.mark.asyncio
async def test_new_units_travel_with_the_turn_prompt(guard_sessions) -> None:
    _engine, open_owner = guard_sessions
    shield = _Shield()
    await _check(PromptGuardMount(shield.client()), open_owner(), texts=[_event(i) + "x" * 9000 for i in range(3)])
    assert len(shield.payloads) >= 2
    assert all(call["userPrompt"] == "Rename the finding field." and call["documents"] for call in shield.payloads)


@pytest.mark.asyncio
async def test_window_resends_recent_checked_text_up_to_the_limit(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(i) + "x" * 2400 for i in range(6)]
    await _check(mount, owner, texts=texts)
    mark = len(shield.payloads)
    custody = await _check(mount, owner, texts=texts)
    calls = shield.since(mark)
    sent = "\n".join(document for call in calls for document in call["documents"])
    assert "EVT-005" in sent and "EVT-002" in sent
    assert "EVT-001" not in sent and "EVT-000" not in sent
    assert all(call["userPrompt"] == "Rename the finding field." for call in calls)
    check = _last_check(engine, custody)
    assert (check["schema_version"], check["window_units"], check["calls_sent"]) == (3, 4, 1)
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts)
    assert shield.since(mark) == []


@pytest.mark.asyncio
async def test_window_size_zero_matches_prompt_with_new_units_only(guard_sessions, monkeypatch) -> None:
    _engine, open_owner = guard_sessions
    monkeypatch.setattr(prompt_guard, "PROMPT_GUARD_WINDOW_CHARACTERS", 0)
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    await _check(mount, owner, texts=[_event(0)])
    mark = len(shield.payloads)
    await _check(mount, owner, texts=[_event(0), _event(1)])
    sent = shield.since(mark)
    assert len(sent) == 1 and "EVT-001" in str(sent) and "EVT-000" not in str(sent)
    assert sent[0]["userPrompt"] == "Rename the finding field."
    mark = len(shield.payloads)
    await _check(mount, owner, texts=[_event(0), _event(1)])
    assert shield.since(mark) == []


@pytest.mark.asyncio
async def test_reuse_expires_from_admission_without_refresh_on_use(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    clock = [100.0]
    shield = _Shield()
    mount = PromptGuardMount(shield.client(), reuse_clock=lambda: clock[0])
    owner = open_owner()
    await _check(mount, owner, texts=[_event(0)])
    clock[0] += 40_000
    await _check(mount, owner, texts=[_event(0)])
    mark = len(shield.payloads)
    clock[0] += 46_401
    custody = await _check(mount, owner, texts=[_event(0)])
    assert any("EVT-000" in str(call) for call in shield.since(mark))
    check = _last_check(engine, custody)
    assert (check["units_scanned"], check["window_units"]) == (2, 0)


@pytest.mark.asyncio
async def test_unit_first_seen_in_a_check_is_sent_once_with_that_check_prompt(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    await _check(mount, owner, texts=[_event(0)], user="Check the first item")
    first = list(shield.payloads)
    assert sum("EVT-000" in str(call) for call in first) == 1
    assert all(call["userPrompt"] == "Check the first item" for call in first)
    custody = await _check(mount, owner, texts=[_event(0), _event(1)], user="Check the next item")
    check = _last_check(engine, custody)
    assert check["units_scanned"] == 1
    assert any(call["userPrompt"] == "Check the next item" and "EVT-000" in str(call) for call in shield.since(len(first)))


@pytest.mark.asyncio
async def test_unit_allowed_under_another_key_version_is_inspected_again(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    custodies: list[ProviderCallCustody] = []
    await _check(mount, owner, texts=[_event(1)], custody_out=custodies)
    session_id = custodies[0].context.fence.session_id

    def document_key(version: int, index: int) -> Any:
        digest = hashlib.sha256(_event(index).encode("utf-8")).digest()
        return (version, session_id, mount.client.policy_fingerprint, "required", "advisor", "document", (digest,))

    # The only way to hold an entry of another version is to place it in the process-local cache directly. The
    # version 3 entry is the positive control: the same shape at the current version satisfies the lookup.
    mount._allowed_units.admit([document_key(2, 0), document_key(3, 2)])
    mark = len(shield.payloads)
    custody = await _check(mount, owner, texts=[_event(0), _event(2)])
    check = _last_check(engine, custody)
    assert (check["units_scanned"], check["units_reused"]) == (1, 2), "only the version 2 entry fails its lookup"
    # The new-unit call comes first and carries only the unit whose entry missed; the reused one travels in the window.
    new_call, window_call = shield.since(mark)
    assert (_markers([new_call]), _markers([window_call])) == (["EVT-000"], ["EVT-002"])


class _OneFailureShield(_Shield):
    def __init__(self, status: int) -> None:
        super().__init__()
        self.status = status

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if not self.payloads:
            self.payloads.append(json.loads(request.content))
            return httpx.Response(self.status)
        return await super().__call__(request)


class _OneTransportShield(_Shield):
    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if not self.payloads:
            self.payloads.append(json.loads(request.content))
            raise httpx.ConnectError("simulated connection failure", request=request)
        return await super().__call__(request)


class _SecondCallFailureShield(_Shield):
    fail_after_first: bool = True

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.failure = "service_error" if self.fail_after_first and self.payloads else None
        return await super().__call__(request)


async def _refusal(check: Awaitable[object]) -> PromptGuardRefused | None:
    """The check's refusal, or ``None`` when it admitted dispatch."""
    try:
        await check
    except PromptGuardRefused as refusal:
        return refusal
    return None


def _repeated_payloads(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Payloads sent more than once: each is a retry of the same physical call."""
    encoded = [json.dumps(payload, sort_keys=True) for payload in payloads]
    return [payload for payload, text in zip(payloads, encoded, strict=True) if encoded.count(text) > 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
async def test_rate_limit_and_service_failure_get_one_retry(guard_sessions, status: int) -> None:
    engine, open_owner = guard_sessions
    shield = _OneFailureShield(status)
    custodies: list[ProviderCallCustody] = []
    refusal = await _refusal(_check(PromptGuardMount(shield.client()), open_owner(), texts=[_event(0)], custody_out=custodies))
    assert len(shield.payloads) == 2
    assert shield.payloads[1] == shield.payloads[0], "the failed call is sent again with the same payload"
    assert refusal is None
    check = _last_check(engine, custodies[0])
    assert (check["calls_planned"], check["calls_sent"], check["calls_retried"]) == (1, 1, 1)


@pytest.mark.asyncio
async def test_other_http_status_does_not_retry(guard_sessions) -> None:
    _engine, open_owner = guard_sessions
    shield = _OneFailureShield(400)
    refusal = await _refusal(_check(PromptGuardMount(shield.client()), open_owner(), texts=[_event(0)]))
    assert refusal is not None and shield.payloads
    assert _repeated_payloads(shield.payloads) == []


@pytest.mark.asyncio
async def test_transport_failure_gets_one_retry(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _OneTransportShield()
    custodies: list[ProviderCallCustody] = []
    refusal = await _refusal(_check(PromptGuardMount(shield.client()), open_owner(), texts=[_event(0)], custody_out=custodies))
    assert len(shield.payloads) == 2
    assert shield.payloads[1] == shield.payloads[0], "the failed call is sent again with the same payload"
    assert refusal is None
    assert _last_check(engine, custodies[0])["calls_retried"] == 1


@pytest.mark.asyncio
async def test_completed_allow_is_admitted_after_service_error(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _SecondCallFailureShield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(i) + "x" * 9000 for i in range(2)]
    with pytest.raises(PromptGuardRefused):
        await _check(mount, owner, texts=texts)
    shield.fail_after_first = False
    custody = await _check(mount, owner, texts=texts)
    check = _last_check(engine, custody)
    # The first batch packs the remaining message evidence with the first event.
    assert check["units_reused"] == 2, "the batch allowed before the service error is admitted"
    assert check["units_scanned"] == 1


@pytest.mark.asyncio
async def test_window_uses_only_text_in_the_current_request(guard_sessions) -> None:
    _engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    await _check(mount, owner, texts=[_event(0), _event(1)])
    mark = len(shield.payloads)
    await _check(mount, owner, texts=[_event(0)])
    assert "EVT-000" in str(shield.since(mark))
    assert "EVT-001" not in str(shield.since(mark))


@pytest.mark.asyncio
async def test_blocked_call_is_not_retried(guard_sessions) -> None:
    _engine, open_owner = guard_sessions
    shield = _Shield()
    shield.blocked_markers = {"Rename"}
    refusal = await _refusal(_check(PromptGuardMount(shield.client()), open_owner(), texts=[_event(0)]))
    assert refusal is not None and refusal.disposition == "blocked" and shield.payloads
    assert _repeated_payloads(shield.payloads) == []


@pytest.mark.asyncio
async def test_service_failure_is_retried_at_most_once(guard_sessions) -> None:
    _engine, open_owner = guard_sessions
    shield = _Shield()
    shield.failure = "service_error"
    refusal = await _refusal(_check(PromptGuardMount(shield.client()), open_owner(), texts=[_event(0)]))
    assert refusal is not None and shield.payloads
    assert shield.payloads.count(shield.payloads[0]) == 2, "the failed call is sent once and retried once"
    assert len(shield.payloads) == 2


class _SecondCallInvalidShield(_Shield):
    fail_after_first: bool = True

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.failure = "invalid_response" if self.fail_after_first and self.payloads else None
        return await super().__call__(request)


class _WindowFailureShield(_Shield):
    window_failure: str | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        window = "EVT-000" in str(payload["documents"]) and "EVT-001" not in str(payload["documents"])
        self.failure = self.window_failure if window else None
        return await super().__call__(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["blocked", "invalid_response"])
async def test_blocked_and_invalid_checks_admit_no_partial_allows(guard_sessions, outcome: str) -> None:
    engine, open_owner = guard_sessions
    shield = _SecondCallInvalidShield() if outcome == "invalid_response" else _Shield()
    if outcome == "blocked":
        shield.blocked_markers = {"EVT-001"}
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(i) + "x" * 9000 for i in range(2)]
    with pytest.raises(PromptGuardRefused):
        await _check(mount, owner, texts=texts)
    shield.failure = None
    shield.blocked_markers.clear()
    if isinstance(shield, _SecondCallInvalidShield):
        shield.fail_after_first = False
    mark = len(shield.payloads)
    custody = await _check(mount, owner, texts=texts)
    assert _last_check(engine, custody)["units_reused"] == 0, "the batch allowed before the stopping call is not admitted"
    assert _markers(shield.since(mark)) == ["EVT-000", "EVT-001"]


@pytest.mark.asyncio
async def test_window_retry_and_completed_new_call_admission(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _WindowFailureShield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    await _check(mount, owner, texts=[_event(0)])
    shield.window_failure = "service_error"
    custodies: list[ProviderCallCustody] = []
    with pytest.raises(PromptGuardRefused):
        await _check(mount, owner, texts=[_event(0), _event(1)], custody_out=custodies)
    refused_check = _last_check(engine, custodies[0])
    assert (refused_check["calls_retried"], refused_check["window_units"]) == (1, 2)
    shield.window_failure = None
    custody = await _check(mount, owner, texts=[_event(0), _event(1)])
    assert _last_check(engine, custody)["units_scanned"] == 0


@pytest.mark.asyncio
async def test_cancelled_window_call_admits_completed_new_call(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _WindowFailureShield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    await _check(mount, owner, texts=[_event(0)])
    shield.window_failure = "hang"
    custodies: list[ProviderCallCustody] = []
    pending = asyncio.create_task(_check(mount, owner, texts=[_event(0), _event(1)], custody_out=custodies))
    try:
        await asyncio.wait_for(shield.entered.wait(), timeout=60)
    except TimeoutError:
        pending.cancel()
        await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), timeout=60)
        assert shield.entered.is_set(), "The window call must start before cancellation"
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, timeout=60)
    cancelled = _last_check(engine, custodies[0])
    assert (cancelled["disposition"], cancelled["reason"]) == ("cancelled", "cancelled")
    # The new call completed and the window call was in flight when the cancellation arrived; both count as sent.
    assert (cancelled["calls_planned"], cancelled["calls_sent"], cancelled["calls_reused"], cancelled["calls_retried"]) == (2, 2, 0, 0)
    shield.window_failure = None
    custody = await _check(mount, owner, texts=[_event(0), _event(1)])
    assert _last_check(engine, custody)["units_scanned"] == 0


@pytest.mark.asyncio
async def test_calls_and_text_per_check_stay_bounded_at_two_history_sizes(guard_sessions) -> None:
    _engine, open_owner = guard_sessions
    metrics: list[tuple[int, int]] = []
    max_calls_per_check = 1 + 1  # One packed new-text batch and one bounded window batch.
    max_new_document_characters = len("Message 1, content part 200:\n") + len(_event(999) + "x" * 150)
    max_document_characters_per_check = max_new_document_characters + prompt_guard.PROMPT_GUARD_WINDOW_CHARACTERS
    for size in (10, 200):
        shield = _Shield()
        mount = PromptGuardMount(shield.client())
        owner = open_owner()
        history = [_event(index) + "x" * 150 for index in range(size)]
        await _check(mount, owner, texts=history)
        mark = len(shield.payloads)
        await _check(mount, owner, texts=[*history, _event(999) + "x" * 150])
        calls = shield.since(mark)
        document_characters = sum(len(document) for call in calls for document in call["documents"])
        metrics.append((len(calls), document_characters))
        assert len(calls) <= max_calls_per_check
        assert document_characters <= max_document_characters_per_check
        assert all(call["userPrompt"] == "Rename the finding field." for call in calls)
    assert metrics[1][0] <= max_calls_per_check
    assert metrics[1][1] <= max_document_characters_per_check


def test_shape_helper_tells_the_two_record_shapes_apart() -> None:
    common = {
        "audit_id": "audit",
        "operation_id": "operation",
        "operation_epoch": 1,
        "role": "composer",
        "adapter": "azure_prompt_shields",
        "mode": "required",
        "policy_fingerprint": "a" * 64,
        "request_hash": "b" * 64,
        "disposition": "allow",
        "reason": "clean",
        "started_at": "2026-01-01T00:00:00Z",
        "duration_ms": 1,
        "units_scanned": 1,
        "units_reused": 0,
    }
    stored_v2 = json.loads(json.dumps({"schema_version": 2, **common}))
    stored_v3 = json.loads(
        json.dumps(
            {
                "schema_version": 3,
                **common,
                "calls_planned": 1,
                "calls_sent": 1,
                "calls_reused": 0,
                "calls_retried": 0,
                "window_units": 0,
                "window_characters": 0,
            }
        )
    )
    assert_prompt_guard_check_shape(stored_v2, schema_version=2)
    assert_prompt_guard_check_shape(stored_v3)
    # The helper expecting one version does not take a record of the other.
    with pytest.raises(AssertionError):
        assert_prompt_guard_check_shape(stored_v2)
    with pytest.raises(AssertionError):
        assert_prompt_guard_check_shape(stored_v3, schema_version=2)


class _PromptOmittingClient(AzurePromptGuardClient):
    """Plans calls that leave the check prompt out while ``omit`` is set."""

    omit = True

    def plan_calls(self, request: PromptGuardRequest) -> PromptGuardCallPlan:
        plan = super().plan_calls(request)
        if not self.omit or type(plan.calls) is not tuple:
            return plan
        return PromptGuardCallPlan(
            tuple(
                PromptGuardCall(
                    json.dumps({"userPrompt": "", "documents": [request.documents[index] for index in call.document_indexes]}).encode(),
                    call.document_indexes,
                    False,
                )
                for call in plan.calls
            )
        )


async def _prompt_only_check(
    mount: PromptGuardMount, owner: ProviderInvocationOwner, *, user: str, custody_out: list[ProviderCallCustody]
) -> None:
    custody = owner.mint(ProviderInvocationFamily.ADVISOR)
    custody_out.append(custody)
    await enforce_prompt_guard(
        mount=mount,
        mode="required",
        role="advisor",
        provider_custody=custody,
        messages=[{"role": "user", "content": user}],
        user_prompt=user,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["prompt", "documents", "window"])
async def test_call_plan_without_the_prompt_is_refused_and_admits_nothing(guard_sessions, arm: str) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    settings = PromptGuardSettings(endpoint="https://guard.example.test", subscription_key="fixture-guard-key")
    client = _PromptOmittingClient(settings, http_transport=httpx.MockTransport(shield))
    mount = PromptGuardMount(client)
    owner = open_owner()
    user = "Rename the finding field."
    custodies: list[ProviderCallCustody] = []

    def check() -> Awaitable[object]:
        if arm == "prompt":
            return _prompt_only_check(mount, owner, user=user, custody_out=custodies)
        return _check(mount, owner, texts=[_event(0)], user=user, custody_out=custodies)

    if arm == "window":
        client.omit = False
        assert await _refusal(check()) is None
        client.omit = True
    held = mount.reused_unit_count
    mark = len(shield.payloads)
    refusal = await _refusal(check())
    assert refusal is not None and refusal.to_payload()["error_type"] == "prompt_guard_unsupported_input"
    assert _last_check(engine, custodies[-1])["reason"] == "unsupported_input"
    assert shield.since(mark) == []
    assert mount.reused_unit_count == held, "a refused plan admits nothing"
    client.omit = False
    mark = len(shield.payloads)
    assert await _refusal(check()) is None
    sent = shield.since(mark)
    assert len(sent) == 1 and sent[0]["userPrompt"] == user
    assert _last_check(engine, custodies[-1])["calls_sent"] == 1


class _ClosingTransport(httpx.MockTransport):
    """Fails or holds the transport close as the shield's ``close`` says."""

    def __init__(self, shield: _StoppingShield) -> None:
        super().__init__(shield)
        self._shield = shield

    async def aclose(self) -> None:
        if self._shield.close == "error":
            raise httpx.CloseError("transport close failed")
        if self._shield.close == "hold":
            self._shield.closing.set()
            await asyncio.Event().wait()


class _StoppingShield(_Shield):
    """While ``stopping``, allows the first call and ends the check at the next with ``outcome``."""

    def __init__(self, outcome: str) -> None:
        super().__init__()
        self.outcome = outcome
        self.stopping = True
        self.close: str | None = None
        self.closing = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        stop = self.stopping and bool(self.payloads)
        self.failure = "invalid_response" if stop and self.outcome == "invalid_response" else None
        self.blocked_markers = {"EVT-001"} if stop and self.outcome == "blocked" else set()
        return await super().__call__(request)

    def client(self, endpoint: str = "https://guard.example.test", *, timeout_seconds: float = 10.0) -> AzurePromptGuardClient:
        settings = PromptGuardSettings(endpoint=endpoint, subscription_key="fixture-guard-key", timeout_seconds=timeout_seconds)
        return AzurePromptGuardClient(settings, http_transport=_ClosingTransport(self))


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["blocked", "invalid_response"])
@pytest.mark.parametrize("ending", ["close_error", "deadline", "cancelled"])
async def test_blocked_or_invalid_call_admits_nothing_whatever_the_close_outcome(
    guard_sessions, monkeypatch: pytest.MonkeyPatch, outcome: str, ending: str
) -> None:
    engine, open_owner = guard_sessions
    shield = _StoppingShield(outcome)
    shield.close = "error" if ending == "close_error" else "hold"
    # The held close ends at the check deadline, or at the cancellation below. The test moves the loop clock past the
    # 60 second deadline once the close is held, so the deadline arrives at that point and never from elapsed time.
    loop_clock_offset = [0.0]
    if ending == "deadline":
        loop = asyncio.get_running_loop()
        loop_time = loop.time
        monkeypatch.setattr(loop, "time", lambda: loop_time() + loop_clock_offset[0])
    mount = PromptGuardMount(shield.client(timeout_seconds=60.0 if ending == "deadline" else 10.0))
    owner = open_owner()
    texts = [_event(i) + "x" * 9000 for i in range(2)]
    custodies: list[ProviderCallCustody] = []
    pending = asyncio.create_task(_check(mount, owner, texts=texts, custody_out=custodies))
    closing = True
    if ending != "close_error":
        try:
            await asyncio.wait_for(shield.closing.wait(), timeout=60)
        except TimeoutError:
            closing = False
        if ending == "deadline" and closing:
            loop_clock_offset[0] = 61.0
        else:
            pending.cancel()
    (result,) = await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), timeout=60)
    assert closing, "the request context must start closing before the deadline or the cancellation"
    if ending == "cancelled":
        assert isinstance(result, asyncio.CancelledError)
    else:
        assert isinstance(result, PromptGuardRefused)
        # The refusal is the one the completed call decision gives.
        assert (result.disposition, result.http_status, result.to_payload()["error_type"]) == {
            "blocked": ("blocked", 422, "prompt_guard_blocked"),
            "invalid_response": ("unavailable", 503, "prompt_guard_unavailable"),
        }[outcome]
    assert len(shield.payloads) == 2
    first = _last_check(engine, custodies[0])
    # The completed call decision is recorded whatever the close, the deadline or a cancellation then does.
    assert (first["disposition"], first["reason"]) == {
        "blocked": ("blocked", "policy_blocked"),
        "invalid_response": ("unavailable", "invalid_response"),
    }[outcome]
    assert (first["calls_planned"], first["calls_sent"], first["calls_reused"], first["calls_retried"]) == (2, 2, 0, 0)
    shield.stopping = False
    shield.close = None
    mark = len(shield.payloads)
    custody = await _check(mount, owner, texts=texts)
    check = _last_check(engine, custody)
    assert check["units_reused"] == 0, "the batch allowed before the stopping call is not admitted"
    assert (check["units_scanned"], check["window_units"]) == (3, 0)
    assert _markers(shield.since(mark)) == ["EVT-000", "EVT-001"]


class _StoppingDecisionClient(AzurePromptGuardClient):
    """Gives ``stop_decision`` for every call after the first while it is set."""

    stop_decision: PromptGuardDecision | None = None
    calls = 0

    async def inspect_call(self, call: PromptGuardCall) -> PromptGuardCallResult:
        result = await super().inspect_call(call)
        self.calls += 1
        if self.stop_decision is not None and self.calls > 1:
            return PromptGuardCallResult(self.stop_decision)
        return result


def _stopping_decision_mount(reason: PromptGuardReason) -> tuple[_StoppingShield, _StoppingDecisionClient, PromptGuardMount]:
    """A mount whose second call ends the check with ``unavailable/<reason>`` and whose transport close fails."""
    shield = _StoppingShield("blocked")
    shield.stopping = False
    shield.close = "error"
    settings = PromptGuardSettings(endpoint="https://guard.example.test", subscription_key="fixture-guard-key")
    client = _StoppingDecisionClient(settings, http_transport=_ClosingTransport(shield))
    client.stop_decision = PromptGuardDecision("unavailable", reason)
    return shield, client, PromptGuardMount(client)


def _call_counts(check: dict[str, Any]) -> tuple[object, ...]:
    return (check["calls_planned"], check["calls_sent"], check["calls_reused"], check["calls_retried"])


@pytest.mark.asyncio
async def test_call_decision_outside_partial_admission_admits_nothing_after_a_failing_close(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    # A client may end a check with any owned unavailable decision; only a timeout, a service error or a cancellation
    # lets completed allows be admitted.
    shield, client, mount = _stopping_decision_mount("unsupported_input")
    owner = open_owner()
    texts = [_event(i) + "x" * 9000 for i in range(2)]
    custodies: list[ProviderCallCustody] = []
    refusal = await _refusal(_check(mount, owner, texts=texts, custody_out=custodies))
    assert refusal is not None and refusal.to_payload()["error_type"] == "prompt_guard_unsupported_input"
    assert len(shield.payloads) == 2
    first = _last_check(engine, custodies[0])
    # The call that ended the check gives the recorded decision, even though closing the connection then failed.
    assert (first["disposition"], first["reason"]) == ("unavailable", "unsupported_input")
    assert _call_counts(first) == (2, 2, 0, 0)
    client.stop_decision = None
    shield.close = None
    mark = len(shield.payloads)
    custody = await _check(mount, owner, texts=texts)
    check = _last_check(engine, custody)
    assert check["units_reused"] == 0, "the batch allowed before the stopping call is not admitted"
    assert (check["units_scanned"], check["window_units"]) == (3, 0)
    assert _markers(shield.since(mark)) == ["EVT-000", "EVT-001"]


@pytest.mark.asyncio
async def test_completed_timeout_followed_by_a_failing_close_is_recorded_as_timeout(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield, client, mount = _stopping_decision_mount("timeout")
    owner = open_owner()
    texts = [_event(i) + "x" * 9000 for i in range(2)]
    custodies: list[ProviderCallCustody] = []
    refusal = await _refusal(_check(mount, owner, texts=texts, custody_out=custodies))
    assert refusal is not None and refusal.to_payload()["error_type"] == "prompt_guard_unavailable"
    first = _last_check(engine, custodies[0])
    assert (first["disposition"], first["reason"]) == ("unavailable", "timeout")
    assert _call_counts(first) == (2, 2, 0, 0)
    client.stop_decision = None
    shield.close = None
    custody = await _check(mount, owner, texts=texts)
    check = _last_check(engine, custody)
    # A timeout permits partial admission: the batch allowed before it is reused.
    assert (check["units_scanned"], check["units_reused"]) == (1, 2)


@pytest.mark.asyncio
async def test_client_authored_unconfigured_decision_followed_by_a_failing_close_raises_integrity(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield, _client, mount = _stopping_decision_mount("guard_not_configured")
    owner = open_owner()
    texts = [_event(i) + "x" * 9000 for i in range(2)]
    custodies: list[ProviderCallCustody] = []
    (result,) = await asyncio.gather(_check(mount, owner, texts=texts, custody_out=custodies), return_exceptions=True)
    assert type(result) is AuditIntegrityError, result
    assert "enforcer-only outcome" in str(result)
    assert len(shield.payloads) == 2
    with pytest.raises(IndexError):
        _last_check(engine, custodies[0])
    assert mount.reused_unit_count == 0, "an integrity failure admits nothing"


@pytest.mark.asyncio
async def test_allowed_calls_followed_by_a_failing_close_are_recorded_as_service_error(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _StoppingShield("blocked")
    shield.stopping = False
    shield.close = "error"
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(i) + "x" * 9000 for i in range(2)]
    custodies: list[ProviderCallCustody] = []
    refusal = await _refusal(_check(mount, owner, texts=texts, custody_out=custodies))
    assert refusal is not None and refusal.to_payload()["error_type"] == "prompt_guard_unavailable"
    assert len(shield.payloads) == 2
    first = _last_check(engine, custodies[0])
    assert (first["disposition"], first["reason"]) == ("unavailable", "service_error")
    assert _call_counts(first) == (2, 2, 0, 0)
    shield.close = None
    mark = len(shield.payloads)
    custody = await _check(mount, owner, texts=texts)
    check = _last_check(engine, custody)
    # Both calls completed with allow before the close failed, so both batches are admitted.
    assert (check["units_scanned"], check["units_reused"]) == (0, 3)
    assert all(call["userPrompt"] == "Rename the finding field." for call in shield.since(mark))


@pytest.mark.asyncio
async def test_audit_counts_every_planned_call_when_a_call_stops_the_check(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    shield.blocked_markers = {"EVT-000"}
    custodies: list[ProviderCallCustody] = []
    texts = [_event(i) + "x" * 9000 for i in range(3)]
    refusal = await _refusal(_check(PromptGuardMount(shield.client()), open_owner(), texts=texts, custody_out=custodies))
    assert refusal is not None and refusal.disposition == "blocked"
    assert len(shield.payloads) == 1
    check = _last_check(engine, custodies[0])
    assert_prompt_guard_check_shape(check)
    assert (check["calls_planned"], check["calls_sent"], check["calls_reused"]) == (3, 1, 0)


class _OpenFailingTransport(httpx.MockTransport):
    """A transport that fails to open, so no planned call is sent."""

    async def __aenter__(self) -> _OpenFailingTransport:
        raise httpx.ConnectError("transport open failed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        # (disposition, reason, calls_planned, calls_sent, calls_reused, calls_retried)
        ("every_call_sent", ("allow", "clean", 3, 3, 0, 0)),
        ("exact_payload_reused", ("allow", "clean", 1, 0, 1, 0)),
        ("call_stops_the_check", ("blocked", "policy_blocked", 3, 1, 0, 0)),
        ("transport_fails_to_open", ("unavailable", "service_error", 1, 0, 0, 0)),
    ],
)
async def test_guard_audit_record_reports_call_counts(guard_sessions, case: str, expected: tuple[object, ...]) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    if case == "call_stops_the_check":
        shield.blocked_markers = {"EVT-000"}
    if case == "transport_fails_to_open":
        settings = PromptGuardSettings(endpoint="https://guard.example.test", subscription_key="fixture-guard-key")
        mount = PromptGuardMount(AzurePromptGuardClient(settings, http_transport=_OpenFailingTransport(shield)))
    else:
        mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(0)] if case in {"exact_payload_reused", "transport_fails_to_open"} else [_event(i) + "x" * 9000 for i in range(3)]
    if case == "exact_payload_reused":
        # The second check sends the allowed unit in its window; the third finds that exact payload allowed.
        await _check(mount, owner, texts=texts)
        await _check(mount, owner, texts=texts)
    mark = len(shield.payloads)
    custodies: list[ProviderCallCustody] = []
    await _refusal(_check(mount, owner, texts=texts, custody_out=custodies))
    check = _last_check(engine, custodies[0])
    assert_prompt_guard_check_shape(check)
    fields = ("disposition", "reason", "calls_planned", "calls_sent", "calls_reused", "calls_retried")
    assert tuple(check[field] for field in fields) == expected
    assert len(shield.since(mark)) == expected[3]
