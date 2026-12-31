"""Prompt guard reuse sends new text and a bounded window in each check.

Every test drives the real Azure client over an HTTP-only simulation and the
real fenced audit path. Each test ends by proving a reuse hit, so the
instrument that shows a re-scan is also shown able to show its absence.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

from elspeth.contracts.prompt_guard import (
    PromptGuardCall,
    PromptGuardCallPlan,
    PromptGuardCallResult,
    PromptGuardClient,
    PromptGuardRequest,
)
from elspeth.web.composer import prompt_guard
from elspeth.web.composer.prompt_guard import PromptGuardMount, PromptGuardRefused
from elspeth.web.composer.prompt_guard_clients import AzurePromptGuardClient
from elspeth.web.composer.provider_quota import ProviderCallCustody
from tests.helpers.prompt_guard_shield import _check, _event, _last_check, _markers, _Shield


class _SwitchablePolicyClient(PromptGuardClient):
    """Same transport, operator-switchable policy identity (one shared mount)."""

    def __init__(self, inner: AzurePromptGuardClient) -> None:
        self._inner = inner
        self.fingerprint = inner.policy_fingerprint

    @property
    def adapter(self) -> str:
        return self._inner.adapter

    @property
    def policy_fingerprint(self) -> str:
        return self.fingerprint

    @property
    def timeout_seconds(self) -> float:
        return self._inner.timeout_seconds

    def plan_calls(self, request: PromptGuardRequest) -> PromptGuardCallPlan:
        return self._inner.plan_calls(request)

    def request_context(self):
        return self._inner.request_context()

    async def inspect_call(self, call: PromptGuardCall) -> PromptGuardCallResult:
        return await self._inner.inspect_call(call)


@pytest.mark.asyncio
async def test_documents_sent_per_check_stay_flat_as_the_transcript_grows(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    calls_per_check: list[int] = []
    recorded_counts: list[tuple[object, object]] = []
    for turn in range(1, 13):
        mark = len(shield.payloads)
        custody = await _check(mount, owner, texts=[_event(index) for index in range(turn)], user=f"Turn {turn}: rename the field.")
        sent = shield.since(mark)
        assert f"EVT-{turn - 1:03d}" in _markers(sent)
        assert all(payload["userPrompt"] == f"Turn {turn}: rename the field." for payload in sent)
        calls_per_check.append(len(sent))
        check = _last_check(engine, custody)
        assert (check["disposition"], check["reason"]) == ("allow", "clean")
        recorded_counts.append((check.get("units_scanned"), check.get("units_reused")))
    assert calls_per_check == [1] + [2] * 11
    assert recorded_counts == [(2, 0)] + [(1, turn) for turn in range(2, 13)]


@pytest.mark.asyncio
async def test_shifted_position_label_does_not_defeat_reuse(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(index) for index in range(1, 5)]
    await _check(mount, owner, texts=texts)
    mark = len(shield.payloads)
    # A new leading unit shifts every later "content part N" label by one.
    custody = await _check(mount, owner, texts=[_event(0), *texts])
    sent = shield.since(mark)
    assert "EVT-000" in str(sent) and "EVT-004" in str(sent)
    assert all(payload["userPrompt"] == "Rename the finding field." for payload in sent)
    check = _last_check(engine, custody)
    assert check["units_scanned"] == 1, "only the new leading unit is scanned; the shifted units are reused"


@pytest.mark.asyncio
async def test_exact_window_payload_can_be_reused(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(index) for index in range(4)]
    await _check(mount, owner, texts=texts)
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts)
    assert len(shield.since(mark)) == 1
    mark = len(shield.payloads)
    custody = await _check(mount, owner, texts=texts)
    assert shield.since(mark) == []
    check = _last_check(engine, custody)
    assert (check["disposition"], check["reason"], check["adapter"]) == ("allow", "clean", "azure_prompt_shields")
    assert check["units_scanned"] == 0
    assert check["units_reused"] == 5
    assert check["schema_version"] == 3


@pytest.mark.asyncio
async def test_every_document_call_carries_the_user_prompt(guard_sessions) -> None:
    _engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    user = "Please rename the field EVT-USER."
    await _check(mount, owner, texts=[_event(index) for index in range(3)], user=user)
    prompt_calls = [payload for payload in shield.payloads if payload["userPrompt"]]
    document_calls = [payload for payload in shield.payloads if payload["documents"]]
    assert prompt_calls and document_calls
    assert all(payload["userPrompt"] == user for payload in document_calls)
    assert all("EVT-USER" not in document for payload in document_calls for document in payload["documents"])


@pytest.mark.asyncio
async def test_one_changed_byte_rescans_only_that_unit(guard_sessions) -> None:
    _engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(index) for index in range(5)]
    await _check(mount, owner, texts=texts)
    changed = [*texts[:2], _event(2, "!"), *texts[3:]]
    mark = len(shield.payloads)
    await _check(mount, owner, texts=changed)
    assert "EVT-002" in _markers(shield.since(mark))
    assert all(payload["userPrompt"] == "Rename the finding field." for payload in shield.since(mark))
    mark = len(shield.payloads)
    await _check(mount, owner, texts=changed)
    assert _markers(shield.since(mark)) == [f"EVT-{index:03d}" for index in range(5)]
    mark = len(shield.payloads)
    await _check(mount, owner, texts=changed)
    assert shield.since(mark) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("dimension", ["session", "policy", "mode", "role", "slot"])
async def test_reuse_never_crosses_session_policy_mode_role_or_slot(guard_sessions, dimension: str) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    client = _SwitchablePolicyClient(shield.client())
    mount = PromptGuardMount(client)
    owner = open_owner()
    texts = [_event(index) for index in range(3)]
    await _check(mount, owner, texts=texts)
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts)
    assert _markers(shield.since(mark)) == [f"EVT-{index:03d}" for index in range(3)]
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts)
    assert shield.since(mark) == [], "control: identical check reuses everything"
    kwargs: dict[str, Any] = {"texts": texts}
    if dimension == "session":
        owner = open_owner()
    elif dimension == "policy":
        client.fingerprint = "b" * 64
    elif dimension == "mode":
        kwargs["mode"] = "debug-when-unconfigured"
    elif dimension == "role":
        kwargs["role"] = "composer"
    else:
        # The exact user prompt text, now a document, is still sent as one.
        kwargs = {"texts": [*texts, "Rename the finding field."]}
    mark = len(shield.payloads)
    custody = await _check(mount, owner, **kwargs)
    sent = shield.since(mark)
    check = _last_check(engine, custody)
    if dimension == "slot":
        # The prompt text travels in every call; the check is that it also goes as a document.
        documents = [document for payload in sent for document in payload["documents"]]
        assert any("Message 1, content part 3:\nRename the finding field." in document for document in documents)
        # The allowed prompt does not satisfy the lookup of the same text as a document unit.
        assert (check["units_scanned"], check["units_reused"]) == (1, 4)
    else:
        assert _markers(sent) == ["EVT-000", "EVT-001", "EVT-002"]
        assert any(payload["userPrompt"] == "Rename the finding field." for payload in sent)
        # A unit allowed in another scope is inspected as a new unit: nothing is reused and no window is sent.
        assert (check["units_scanned"], check["units_reused"], check["window_units"]) == (4, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    ["blocked_document", "blocked_user_prompt", "partial_batch", "service_error", "invalid_response", "timeout", "unsupported_input"],
)
async def test_refused_or_unavailable_check_leaves_nothing_reusable(guard_sessions, outcome: str) -> None:
    _engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    # 9,000-character units: one per packed document and one per Azure call.
    texts = [_event(index) + "x" * 9_000 for index in range(7)]
    user = "Rename the finding field."
    if outcome == "blocked_document":
        shield.blocked_markers = {"EVT-003"}
    elif outcome == "blocked_user_prompt":
        shield.blocked_markers = {"Rename"}
    elif outcome == "partial_batch":
        shield.blocked_markers = {"EVT-006"}
    elif outcome == "unsupported_input":
        texts = [*texts, "EVT-099 " + "y" * 10_001]
    else:
        shield.failure = outcome
    with pytest.raises(PromptGuardRefused):
        await _check(mount, owner, texts=texts, user=user)
    if outcome == "partial_batch":
        allowed_before_refusal = _markers(shield.payloads[:-1])
        assert allowed_before_refusal == [f"EVT-{index:03d}" for index in range(6)], "earlier batches were allowed"
    shield.blocked_markers = set()
    shield.failure = None
    texts = texts[:7]
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts, user=user)
    sent = shield.since(mark)
    assert _markers(sent) == [f"EVT-{index:03d}" for index in range(7)]
    assert any(payload["userPrompt"] == user for payload in sent)
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts, user=user)
    assert len(shield.since(mark)) == 1
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts, user=user)
    assert shield.since(mark) == []


@pytest.mark.asyncio
async def test_cancelled_check_leaves_nothing_reusable(guard_sessions) -> None:
    _engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(index) for index in range(3)]
    shield.failure = "hang"
    task = asyncio.create_task(_check(mount, owner, texts=texts))
    await asyncio.wait_for(shield.entered.wait(), timeout=60)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=60)
    shield.failure = None
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts)
    assert _markers(shield.since(mark)) == ["EVT-000", "EVT-001", "EVT-002"]
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts)
    assert len(shield.since(mark)) == 1
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts)
    assert shield.since(mark) == []


@pytest.mark.asyncio
async def test_one_deadline_covers_all_document_calls(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client(timeout_seconds=0.5))
    owner = open_owner()
    texts = [_event(index) + "x" * 9000 for index in range(2)]
    user = "Rename the finding field."
    shield.failure = "slow"
    custodies: list[ProviderCallCustody] = []
    with pytest.raises(PromptGuardRefused):
        await _check(mount, owner, texts=texts, user=user, custody_out=custodies)
    check = _last_check(engine, custodies[0])
    assert (check["disposition"], check["reason"]) == ("unavailable", "timeout")
    assert (check.get("units_scanned"), check.get("units_reused")) == (3, 0)
    assert len(shield.payloads) == 2
    shield.failure = None
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts, user=user)
    sent = shield.since(mark)
    assert _markers(sent) == ["EVT-000", "EVT-001"]
    assert all(payload["userPrompt"] == user for payload in sent)
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts, user=user)
    assert _markers(shield.since(mark)) == ["EVT-001"]


@pytest.mark.asyncio
async def test_blocked_prompt_refuses_the_document_call_and_counts_submitted_units(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(index) for index in range(3)]
    user = "Rename the finding field."
    shield.blocked_markers = {"Rename"}
    custodies: list[ProviderCallCustody] = []
    with pytest.raises(PromptGuardRefused):
        await _check(mount, owner, texts=texts, user=user, custody_out=custodies)
    sent = list(shield.payloads)
    assert all(payload["userPrompt"] == user for payload in sent)
    assert _markers(sent) == ["EVT-000", "EVT-001", "EVT-002"]
    check = _last_check(engine, custodies[0])
    assert (check["disposition"], check["reason"]) == ("blocked", "policy_blocked")
    assert (check.get("units_scanned"), check.get("units_reused")) == (4, 0)
    shield.blocked_markers = set()
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts, user=user)
    resent = shield.since(mark)
    assert all(payload["userPrompt"] == user for payload in resent)
    assert _markers(resent) == ["EVT-000", "EVT-001", "EVT-002"]
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts, user=user)
    assert _markers(shield.since(mark)) == ["EVT-000", "EVT-001", "EVT-002"]
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts, user=user)
    assert shield.since(mark) == []


@pytest.mark.asyncio
async def test_failed_audit_write_leaves_nothing_reusable(guard_sessions, monkeypatch) -> None:
    _engine, open_owner = guard_sessions
    shield = _Shield()
    mount = PromptGuardMount(shield.client())
    owner = open_owner()
    texts = [_event(index) for index in range(3)]
    original = prompt_guard._persist

    async def failing_persist(**_kwargs: Any) -> None:
        raise RuntimeError("simulated audit write failure")

    monkeypatch.setattr(prompt_guard, "_persist", failing_persist)
    with pytest.raises(RuntimeError, match="simulated audit write failure"):
        await _check(mount, owner, texts=texts)
    monkeypatch.setattr(prompt_guard, "_persist", original)
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts)
    assert _markers(shield.since(mark)) == ["EVT-000", "EVT-001", "EVT-002"]
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts)
    assert _markers(shield.since(mark)) == ["EVT-000", "EVT-001", "EVT-002"]
    mark = len(shield.payloads)
    await _check(mount, owner, texts=texts)
    assert shield.since(mark) == []


@pytest.mark.asyncio
async def test_eviction_only_causes_a_rescan_of_the_evicted_unit(guard_sessions) -> None:
    engine, open_owner = guard_sessions
    shield = _Shield()
    assert "reuse_capacity" in inspect.signature(PromptGuardMount).parameters, "the mount must take a reuse capacity"
    # The bounded cache can evict an admitted document key.
    mount = PromptGuardMount(shield.client(), reuse_capacity=2)
    owner = open_owner()
    await _check(mount, owner, texts=[_event(0)])
    assert mount.reused_unit_count == 2
    mark = len(shield.payloads)
    custody = await _check(mount, owner, texts=[_event(0)])
    assert shield.since(mark)
    assert all(payload["userPrompt"] == "Rename the finding field." for payload in shield.since(mark))
    check = _last_check(engine, custody)
    assert (check["units_scanned"], check["units_reused"]) == (1, 1), "only the evicted unit is scanned again"
