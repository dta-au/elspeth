"""Provider and advisor REQUEST pins for the lead's permitted runner.

The constants are measured by A on the unchanged base.
Builder runs only collect-only on this file.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from elspeth.contracts.hashing import canonical_json
from tests.unit.web.composer.test_session_tool_prompt_guard_projection import invocation as _session_fixture
from tests.unit.web.composer.test_tool_batch_prompt_guard_projection import invocation as _batch_fixture

from ._request_pin_order_constants import EXPECTED_ORDER

EXPECTED = {
    "1b.advisor.prefix": "1f0999eeec4306be3626c9392607ac9d38c317a582b75ad626bf52db6628ecf3",
    "7b.planner.snapshot": "4a2a8446a0a13cf21bc4c0c9c254298a7696d1ea830ef9ad09314b2edc9cff3f",
    "8.loop.fit": "c3e47fb26f909aaeb5029745cac43d106f93bcacda4a44d8862c588da70470f4",
    "12.gateway.projection": "MEASURE-ON-BASE",
    "18.quoted.inspection": "92d29849573ac0c2f7572369b761c5f6d696b1204e559200501807eea3cfe18d",
    "11c.guard.fingerprints": "MEASURE-ON-BASE",
    "24.session.feedback": "292de889fda81c3d08eb907e6cc026fa5e5f2868afef8a6d650dff62e215b3c5",
    "25.batch.argument_error": "ab3a9544c28e49e7348fd3a8a04241336a62292316ac463c9f26b7ba967b9e3e",
    "25.batch.advisor": "MEASURE-ON-BASE",
}


def _check(case_id: str, observed: bytes) -> None:
    digest = hashlib.sha256(observed).hexdigest()
    assert digest == EXPECTED[case_id], f"{case_id} observed {digest}"


def _ordered_key_paths(value: Any, prefix: str = "") -> list[str]:
    paths: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            paths.append(path)
            paths.extend(_ordered_key_paths(child, path))
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            paths.extend(_ordered_key_paths(child, f"{prefix}[{index}]"))
    return paths


def _check_order(case_id: str, kwargs: dict[str, Any]) -> None:
    observed = _ordered_key_paths(kwargs)
    assert observed == EXPECTED_ORDER[case_id], f"{case_id} observed {observed!r}"


@pytest_asyncio.fixture
async def session_pin_invocation(
    composer_service_with_real_sessions: Any,
    result_session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Any:
    async for current in _session_fixture.__wrapped__(composer_service_with_real_sessions, result_session_id, monkeypatch, tmp_path):
        yield current


@pytest_asyncio.fixture
async def batch_pin_invocation(
    composer_service_with_real_sessions: Any,
    result_session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Any:
    async for current in _batch_fixture.__wrapped__(composer_service_with_real_sessions, result_session_id, monkeypatch, tmp_path):
        yield current


@pytest.mark.asyncio
async def test_advisor_prefix_from_real_checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.composer.audit import BufferingRecorder
    from tests.unit.web.composer.test_advisor_cache_prefix import _SKILL, _arguments, _owner, _transport

    owner = _owner(tmp_path, "anthropic/claude-opus-5-5")
    requests = _transport(monkeypatch)
    await owner._call_advisor_with_audit(_arguments("reactive"), recorder=BufferingRecorder())
    prefix = requests[0]["messages"][0]["content"][0]
    assert prefix == {"type": "text", "text": _SKILL, "cache_control": {"type": "ephemeral"}}
    assert list(prefix) == ["type", "text", "cache_control"]
    _check("1b.advisor.prefix", canonical_json(prefix).encode("utf-8"))


@pytest.mark.asyncio
async def test_planner_snapshot_from_real_call(tmp_path: Path, tool_context: Any) -> None:
    from elspeth.web.composer.audit import BufferingRecorder
    from tests.unit.web.composer.test_pipeline_planner import _pipeline, _plan, _response, _ScriptedCompletion

    completion = _ScriptedCompletion(_response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})))
    recorder = BufferingRecorder()
    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=recorder)
    sent = completion.requests[0]
    projection = {"messages": sent["messages"], "tools": sent["tools"]}
    assert list(projection) == ["messages", "tools"]
    assert recorder.llm_calls[0].messages_hash is not None
    _check("7b.planner.snapshot", canonical_json(projection).encode("utf-8"))


@pytest.mark.asyncio
async def test_loop_service_reply_fit_from_real_preparation() -> None:
    from elspeth.contracts.prompt_guard import detach_prompt_guard_messages
    from tests.unit.web.composer.test_compose_loop_context_budget import (
        _GENEROUS_TOKENS,
        _prepare_reply,
        _service,
        _two_round_turn,
    )

    service, _ = _service(_GENEROUS_TOKENS)
    messages, tools, record = await _prepare_reply(service, _two_round_turn(service, "first \u03b1", "second \u03b2"))
    payload = {"messages": detach_prompt_guard_messages(messages)[0], "tools": tools, "budget": record.to_dict()}
    assert list(payload) == ["messages", "tools", "budget"]
    _check("8.loop.fit", canonical_json(payload).encode("utf-8"))


@pytest.mark.asyncio
async def test_gateway_loop_projection_at_provider_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    import litellm

    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer import provider_gateway
    from elspeth.web.composer.audit import BufferingRecorder
    from elspeth.web.composer.prompt_guard import prompt_guard_user_scope
    from elspeth.web.composer.provider_quota import ProviderInvocationFamily
    from tests.fixtures.provider_custody import _fenced_provider_owner

    sent: list[dict[str, Any]] = []
    guarded: list[dict[str, Any]] = []
    real_guard = provider_gateway.require_no_credential_material

    def capture_guard(value: Any, **kwargs: Any) -> Any:
        guarded.append(value)
        return real_guard(value, **kwargs)

    async def completion(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return litellm.ModelResponse(
            model="test/model",
            choices=[{"message": {"role": "assistant", "content": "Done.", "tool_calls": None}}],
            usage={"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        )

    monkeypatch.setattr(litellm, "acompletion", completion)
    monkeypatch.setattr(provider_gateway, "require_no_credential_material", capture_guard)
    messages = [{"role": "system", "content": "Skill \u03b1"}, {"role": "user", "content": "Please continue"}]
    tools = provider_gateway.composer_loop_tool_definitions(ToolContractDialect.NONE)
    with _fenced_provider_owner() as (service, owner, _coordinator), prompt_guard_user_scope("Please continue"):
        custody = owner.mint(ProviderInvocationFamily.PRIMARY)
        await service._provider_gateway._call_llm_with_audit(
            messages, tools, timeout=5, recorder=BufferingRecorder(), provider_custody=custody
        )
    assert len(sent) == 1
    assert [message["role"] for message in sent[0]["messages"]] == ["system", "user"]
    assert guarded == sent[0]["messages"]
    _check("12.gateway.projection", canonical_json(guarded).encode("utf-8"))


@pytest.mark.asyncio
async def test_quoted_inspection_identity_from_real_delivery() -> None:
    from elspeth.contracts.prompt_guard import detach_prompt_guard_evidence
    from elspeth.web.composer.service import _reply_only_messages
    from tests.unit.web.composer.test_turn_effects import _delivery_call, _evidence, _page, _state

    evidence = _evidence()
    admitted, content = _page(0, 6)
    assert evidence.register_blob_page(tool_call_id="page", admitted=admitted, selected_content=content, producer_call_id="producer")
    quoted = _reply_only_messages([{"role": "tool", "tool_call_id": "page", "content": content}], turn_evidence=evidence)
    messages = detach_prompt_guard_evidence(quoted).messages
    attempt = evidence.prepare_delivery(messages, previous_calls=(), tools=None, scope="primary")
    assert evidence.confirm_delivery(attempt, (_delivery_call(messages),))
    payload = json.loads(evidence.review_candidate(candidate="Inspect", request="Inspect", current_state=_state()).payload_json)
    identity = payload["inspection"]["current_candidate_call"]
    assert identity[0] == "physical"
    _check("18.quoted.inspection", canonical_json(identity).encode("utf-8"))


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_tail", [False, True], ids=["roles", "tool_tail"])
async def test_loop_sdk_recursive_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tool_tail: bool) -> None:
    from elspeth.web.composer import provider_gateway
    from elspeth.web.composer.llm_response_parsing import apply_anthropic_cache_markers
    from tests.unit.web.composer.test_llm_sampling_config import _response, _service

    from ._request_pin_inputs import request_inputs

    messages, tools = request_inputs(trust=False)
    assert tools is not None
    if tool_tail:
        messages.pop()
    marked, marked_tools = apply_anthropic_cache_markers(messages, tools, mark_history_tail=True)
    sent: list[dict[str, Any]] = []

    async def capture(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return _response()

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", capture)
    await _service(tmp_path, composer_model="anthropic/claude-opus-5-5")._provider_gateway._call_llm(marked, marked_tools or [])
    assert len(sent) == 1
    assert {message["role"] for message in sent[0]["messages"]} == {"system", "user", "assistant", "tool"}
    assert sent[0]["messages"][-1]["role"] == ("tool" if tool_tail else "user")
    _check_order("O01.loop.tool_tail" if tool_tail else "O01.loop.roles", sent[0])


@pytest.mark.asyncio
async def test_diagnostics_sdk_recursive_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from elspeth.web.composer import provider_gateway
    from tests.unit.web.composer.test_llm_sampling_config import _response, _service

    sent: list[dict[str, Any]] = []

    async def capture(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return _response("diagnostic")

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", capture)
    await _service(tmp_path)._provider_gateway._call_text_llm(
        [{"role": "system", "content": "Diagnostic skill"}, {"role": "user", "content": "Explain this run"}]
    )
    assert len(sent) == 1 and [message["role"] for message in sent[0]["messages"]] == ["system", "user"]
    _check_order("O01.diagnostics", sent[0])


@pytest.mark.asyncio
async def test_advisor_sdk_recursive_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from elspeth.web.composer.audit import BufferingRecorder
    from tests.unit.web.composer.test_advisor_cache_prefix import _arguments, _owner, _transport

    sent = _transport(monkeypatch)
    await _owner(tmp_path, "anthropic/claude-opus-5-5")._call_advisor_with_audit(_arguments("reactive"), recorder=BufferingRecorder())
    assert len(sent) == 1 and sent[0]["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    _check_order("O01.advisor", sent[0])


@pytest.mark.asyncio
async def test_title_sdk_recursive_order(monkeypatch: pytest.MonkeyPatch) -> None:
    import litellm

    from tests.helpers.auto_title import RecordingTitleService, call_auto_title

    sent: list[dict[str, Any]] = []

    async def capture(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return litellm.ModelResponse(choices=[{"message": {"role": "assistant", "content": "Short Pipeline Title"}}])

    monkeypatch.setattr(litellm, "acompletion", capture)
    await call_auto_title(
        service=RecordingTitleService(), user_message="Build a CSV pipeline", model="openai/test", temperature=None, seed=None
    )
    assert len(sent) == 1 and [message["role"] for message in sent[0]["messages"]] == ["system", "user"]
    _check_order("O01.title", sent[0])


@pytest.mark.asyncio
async def test_planner_sdk_recursive_order(tmp_path: Path, tool_context: Any) -> None:
    from elspeth.web.composer.audit import BufferingRecorder
    from tests.unit.web.composer.test_pipeline_planner import _pipeline, _plan, _response, _ScriptedCompletion

    completion = _ScriptedCompletion(_response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})))
    await _plan(tmp_path=tmp_path, tool_context=tool_context, completion=completion, recorder=BufferingRecorder())
    assert len(completion.requests) == 1
    _check_order("O01.planner", completion.requests[0])


@pytest.mark.parametrize("surface", ["loop_tools", "planner_tools"], ids=["loop", "planner"])
def test_probe_recursive_order(surface: str, tmp_path: Path) -> None:
    from elspeth.web.composer.boot_probe import build_composer_probe_requests
    from tests.unit.web.composer.test_llm_sampling_config import _settings

    requests = build_composer_probe_requests(_settings(tmp_path, composer_model="gpt-5.5"))
    request = next(request for request in requests if request.surface == surface)
    kwargs = request.to_litellm_kwargs()
    if surface == "loop_tools":
        assert list(kwargs)[-1] == "max_tokens"
    _check_order("O11.probe.loop" if surface == "loop_tools" else "O11.probe.planner", kwargs)


@pytest.mark.asyncio
async def test_guard_live_fingerprints_and_absent_tools(batch_pin_invocation: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.composer import prompt_guard
    from elspeth.web.composer.advisor_context import _advisor_option_value
    from tests.unit.web.composer.test_tool_batch_prompt_guard_projection import _produce_feedback

    observed_requests: list[tuple[dict[str, Any], Any]] = []
    real_request = prompt_guard._request

    def observe_request(**kwargs: Any) -> Any:
        result = real_request(**kwargs)
        observed_requests.append((kwargs, result))
        return result

    monkeypatch.setattr(prompt_guard, "_request", observe_request)
    await _produce_feedback(batch_pin_invocation, monkeypatch, "advisor")
    assert len(observed_requests) == 3 and observed_requests[1][0]["tools"] == ()
    assert "tools" not in batch_pin_invocation.sdk_requests[1]
    check = batch_pin_invocation.guard_checks()[1]
    source_path = str(Path(batch_pin_invocation.service._data_dir) / "input.csv")
    redacted_path = _advisor_option_value(source_path, key="path")
    assert isinstance(redacted_path, str)
    marker = "<run-data-dir>/input.csv"
    request_kwargs, (original_request, supported) = observed_requests[1]
    assert supported and original_request.request_hash == check["request_hash"]
    messages = [dict(message) for message in request_kwargs["messages"]]
    assert sum(message.get("content", "").count(redacted_path) for message in messages) == 1
    for message in messages:
        if redacted_path in message.get("content", ""):
            message["content"] = message["content"].replace(redacted_path, marker)
    content_parts = request_kwargs["content_parts"]
    assert content_parts is not None
    assert all(
        path not in content
        for parts in content_parts
        if parts is not None
        for part in parts
        for content in (part.text, part.inspection_text or "")
        for path in (redacted_path, source_path)
    )
    normalized_request, normalized_supported = real_request(
        **{**request_kwargs, "messages": messages, "user_prompt": original_request.user_prompt}
    )
    assert normalized_supported and normalized_request.request_hash != check["request_hash"]
    assert check["policy_fingerprint"] == request_kwargs["policy_fingerprint"]
    _check("11c.guard.fingerprints", canonical_json((check["policy_fingerprint"], normalized_request.request_hash)).encode())


@pytest.mark.asyncio
async def test_session_feedback_from_real_dispatch(session_pin_invocation: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.web.composer.test_session_tool_prompt_guard_projection import (
        test_real_session_review_feedback_keeps_exact_wire_and_decoded_guard_input,
    )

    await test_real_session_review_feedback_keeps_exact_wire_and_decoded_guard_input(
        session_pin_invocation, monkeypatch, "argument_error", False
    )
    assert len(session_pin_invocation.feedback) == 1
    _check("24.session.feedback", session_pin_invocation.feedback[0]["content"].encode())


@pytest.mark.asyncio
@pytest.mark.parametrize("producer", ["argument_error", "advisor"])
async def test_batch_feedback_from_real_dispatch(batch_pin_invocation: Any, monkeypatch: pytest.MonkeyPatch, producer: str) -> None:
    from tests.unit.web.composer.test_tool_batch_prompt_guard_projection import _produce_feedback

    tool, _, _ = await _produce_feedback(batch_pin_invocation, monkeypatch, producer)
    if producer == "advisor":
        feedback = json.loads(tool["content"])
        assert type(feedback["advisor_latency_ms"]) is int
        feedback["advisor_latency_ms"] = "<measured-latency>"
        _check("25.batch.advisor", json.dumps(feedback).encode())
    else:
        _check("25.batch.argument_error", tool["content"].encode())
