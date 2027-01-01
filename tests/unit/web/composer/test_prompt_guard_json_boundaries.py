"""Decoded JSON evidence preserves credential boundaries through real producers."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from copy import deepcopy

import litellm
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_messages import AssistantMessage, ToolCallRecord, UserMessage, lower_for_provider
from elspeth.contracts.prompt_guard import PromptGuardToolArgumentParts
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.llm_response_parsing import apply_anthropic_cache_markers
from elspeth.web.composer.pipeline_planner import _assistant_tool_calls_message, _parse_response_tool_calls
from elspeth.web.composer.prompt_guard import prompt_guard_user_scope
from elspeth.web.composer.prompt_guard_rendering import json_argument_content_parts
from elspeth.web.composer.prompts import build_messages
from elspeth.web.composer.provider_quota import ProviderInvocationFamily
from elspeth.web.composer.state import CompositionState, NodeSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tool_offer import ToolOffer
from elspeth.web.credential_guard import CredentialMaterialRefused
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.unit.web.composer.test_pipeline_planner import _pipeline, _plan, _response, _ScriptedCompletion
from tests.unit.web.composer.test_prompt_guard_admission import _checks
from tests.unit.web.composer.test_prompt_guard_admission import authority as _authority
from tests.unit.web.composer.test_prompt_guard_reply_context import _gateway

authority = _authority

_USER = "Review this retained graph configuration."


@settings(max_examples=40)
@given(st.lists(st.text(max_size=80), min_size=1, max_size=8))
def test_argument_parts_preserve_arbitrary_spacing_nested_values_escapes_and_unicode(values: list[str]) -> None:
    prefix = '{\n  "rows"  :  [ '
    separator = " ,\n\t"
    encoded = [json.dumps(value, ensure_ascii=False) for value in values]
    repeated = encoded * (20_000 // max(1, sum(map(len, encoded))) + 2)
    serialized = prefix + separator.join(repeated) + ' ],  "tail" : null\n}'
    allowed_cuts = {
        len(prefix) + sum(len(value) for value in repeated[:end]) + len(separator) * (end - 1) for end in range(1, len(repeated) + 1)
    }
    allowed_cuts.update({serialized.index(' ],  "tail"') + 2, len(serialized) - 2, len(serialized)})

    parts = json_argument_content_parts(serialized)

    assert "".join(part.text for part in parts) == serialized
    assert set(_cumulative_lengths(part.text for part in parts)) <= allowed_cuts


def _cumulative_lengths(values: Iterable[str]) -> Iterator[int]:
    total = 0
    for value in values:
        total += len(value)
        yield total


@pytest.mark.parametrize("border", [9_999, 10_000, 10_001])
def test_argument_parts_cut_at_the_last_real_value_border_within_the_window(border: int) -> None:
    repeated = "0," * 4_998
    serialized = "[" + repeated + " " * (border - len(repeated) - 2) + "0,1]"
    assert serialized.index(",1]") == border

    parts = json_argument_content_parts(serialized)

    assert "".join(part.text for part in parts) == serialized
    assert all(len(part.text) <= 10_000 for part in parts)


def test_one_string_value_over_the_window_remains_one_oversized_value_unit() -> None:
    serialized = '{ "value" : "' + "界" * 10_001 + '" }'
    parts = json_argument_content_parts(serialized)

    assert "".join(part.text for part in parts) == serialized
    assert max(len(part.text) for part in parts) > 10_000


def _options(shape, following):
    if shape == "dataverse":
        options = {
            "environment_url": "https://tenant.crm.dynamics.com",
            "auth": {"method": "managed_identity"},
            "entity": "contact",
            "select": ["contactid", "fullname"],
            "schema": {"mode": "observed"},
        }
        list_key = "select"
    else:
        options = {
            "endpoint": "https://my-resource.cognitiveservices.azure.com",
            "fields": ["content", "title"],
            "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 0},
            "schema": {"mode": "observed"},
        }
        list_key = "fields"
    if following == "at_sign":
        del options[list_key]
        options["z_following"] = "analyst@example.test"
    options["notes"] = "境界の確認"
    return options


def _state(shape, options):
    nodes = ()
    sources = {}
    if shape == "dataverse":
        sources["source"] = SourceSpec(plugin="dataverse", on_success="rows", options=options, on_validation_failure="discard")
    else:
        nodes = (
            NodeSpec(
                id="review",
                node_type="transform",
                plugin="azure_content_safety",
                input="rows",
                on_success="out",
                on_error="discard",
                options=options,
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        )
    return CompositionState(sources=sources, nodes=nodes, edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _tool_messages(options):
    arguments = json.dumps({"pipeline": {"options": options}}, separators=(",", ":"))
    response = _response(("emit_pipeline_proposal", {}))
    response.choices[0].message.tool_calls[0].function.arguments = arguments
    message, calls = _parse_response_tool_calls(
        response, max_tool_calls=1, dialect=ToolContractDialect.NONE, offer=ToolOffer(("emit_pipeline_proposal",))
    )
    return [_assistant_tool_calls_message(message, calls), UserMessage(_USER)]


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["freeform_state", "canonical_planner", "compact_tool_arguments"])
@pytest.mark.parametrize("shape", ["dataverse", "content_safety"])
@pytest.mark.parametrize("following", ["array", "at_sign"])
async def test_public_urls_keep_json_token_boundaries(authority, tmp_path, tool_context, monkeypatch, surface, shape, following):
    engine, _service, owner, coordinator = authority
    options = _options(shape, following)
    state = _state(shape, options)
    gateway, inspected = _gateway(monkeypatch)
    if surface == "canonical_planner":
        from elspeth.core.canonical import canonical_json

        completion = _ScriptedCompletion(_response(("emit_pipeline_proposal", {"pipeline": _pipeline(tmp_path)})))
        await _plan(
            tmp_path=tmp_path,
            tool_context=tool_context,
            completion=completion,
            provider_current_state=state.to_dict(),
            model_overrides={"prompt_guard_mount": gateway.prompt_guard_mount, "prompt_guard_mode": "required"},
        )
        assert len(completion.requests) == 1
        assert canonical_json(state.to_dict()) in completion.requests[0]["messages"][-1]["content"]
    else:
        if surface == "freeform_state":
            catalog = create_catalog_service()
            snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
            messages = build_messages([], state, _USER, PolicyCatalogView.for_trained_operator(catalog, snapshot), plugin_snapshot=snapshot)
        else:
            messages = _tool_messages(options)
        marked, _tools = apply_anthropic_cache_markers(messages, [], mark_history_tail=True)
        expected_wire = lower_for_provider(marked).messages
        sent = []

        async def completion(**kwargs):
            sent.append(deepcopy(kwargs))
            return litellm.ModelResponse(
                model=kwargs["model"],
                usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                choices=[{"message": {"role": "assistant", "content": "Configuration retained for review."}}],
            )

        monkeypatch.setattr(litellm, "acompletion", completion)
        recorder = BufferingRecorder()
        with prompt_guard_user_scope(_USER):
            await gateway._call_llm_with_audit(
                messages, [], timeout=10, recorder=recorder, provider_custody=owner.mint(ProviderInvocationFamily.PRIMARY)
            )
        assert len(sent) == len(recorder.llm_calls) == 1
        assert sent[0]["messages"] == expected_wire
        assert [check["disposition"] for check in _checks(engine)] == ["allow"]
    coordinator.assert_completed()
    documents = "\n".join(document for request in inspected for document in request["documents"])
    url = options["environment_url" if shape == "dataverse" else "endpoint"]
    assert url in documents and "境界の確認" in documents
    assert "\\u5883" not in documents
    if following == "at_sign":
        assert "analyst@example.test" in documents
    else:
        assert all(value in documents for value in options["select" if shape == "dataverse" else "fields"])


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["https://fixture-user:fixture-pass@example.test", "https://example.test?api_key=fixture-value"])
async def test_decoded_credential_tokens_remain_closed_at_physical_guard(authority, monkeypatch, url):
    engine, _service, owner, coordinator = authority
    gateway, inspected = _gateway(monkeypatch)
    serialized = json.dumps({"endpoint": url, "fields": ["content", "title"]}, separators=(",", ":"))
    serialized = serialized.replace("https:", "https\\u003a").replace("@", "\\u0040").replace("api_key", "api\\u005fkey")
    assert json.loads(serialized)["endpoint"] == url
    messages = [
        AssistantMessage(
            content=None,
            tool_calls=(ToolCallRecord("prior-call", "emit_pipeline_proposal", serialized),),
            tool_argument_parts=(PromptGuardToolArgumentParts(0, json_argument_content_parts(serialized)),),
        ),
        UserMessage(_USER),
    ]
    sent = []

    async def completion(**kwargs):
        sent.append(kwargs)
        raise AssertionError("Decoded credential evidence must not enter the SDK")

    monkeypatch.setattr(litellm, "acompletion", completion)
    with prompt_guard_user_scope(_USER), pytest.raises(CredentialMaterialRefused) as caught:
        await gateway._call_llm_with_audit(
            messages, [], timeout=10, recorder=BufferingRecorder(), provider_custody=owner.mint(ProviderInvocationFamily.PRIMARY)
        )
    assert caught.value.surface == "composer_prompt_guard_request"
    assert caught.value.finding.category in {"credential_url", "sensitive_url_parameter"}
    assert sent == inspected == _checks(engine) == []
    coordinator.assert_completed()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["https://fixture-user:fixture-pass@example.test", "https://example.test?api_key=fixture-value"])
async def test_actual_credentials_still_refuse_before_detector_and_sdk(authority, monkeypatch, url):
    engine, _service, owner, coordinator = authority
    gateway, inspected = _gateway(monkeypatch)
    sent = []

    async def completion(**kwargs):
        sent.append(kwargs)
        raise AssertionError("Credential-bearing authoring data must not enter the SDK")

    monkeypatch.setattr(litellm, "acompletion", completion)
    with prompt_guard_user_scope(_USER), pytest.raises(CredentialMaterialRefused) as caught:
        messages = _tool_messages({"endpoint": url, "fields": ["content", "title"]})
        await gateway._call_llm_with_audit(
            messages, [], timeout=10, recorder=BufferingRecorder(), provider_custody=owner.mint(ProviderInvocationFamily.PRIMARY)
        )
    assert caught.value.finding.category in {"credential_url", "sensitive_url_parameter"}
    assert sent == inspected == _checks(engine) == []
    coordinator.assert_completed()
