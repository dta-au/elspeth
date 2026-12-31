"""Advisor-owned stable cache prefix, actual adapter wire and audit accounting."""

from __future__ import annotations

import copy
import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, get_type_hints
from unittest.mock import MagicMock

import litellm
import pytest
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.types.utils import ModelResponse, Usage

from elspeth.contracts.composer_messages import ToolResultMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.hashing import stable_hash
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer import advisor_context, provider_gateway
from elspeth.web.composer.advisor_checkpoint import AdvisorCallMetadata, AdvisorCheckpointOwner
from elspeth.web.composer.advisor_context import AdvisorContextRequest
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.chargeable_admission import ComposerChargeableAdmission
from elspeth.web.composer.discovery_cache import tool_result_content_parts
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.pipeline_planner import PlannerBudgetPolicy, PlannerContinuationBudget
from elspeth.web.composer.provider_quota import admit_provider_attempt, composer_quota_scope
from elspeth.web.composer.tools import ADVISOR_TRIGGER_DETERMINISTIC_EARLY, ADVISOR_TRIGGER_DETERMINISTIC_END
from elspeth.web.composer.turn_effects import TurnEvidence
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import SessionOperationContext, SessionOperationFence, SessionOperationKind
from elspeth.web.coordination.quota_authority import ProviderAttempt
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.protocol import SessionServiceProtocol
from tests.helpers.advisor_review import _TRANSCRIPT_HEADER, _section
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer._advisor_request_builders import advisor_request
from tests.unit.web.composer._helpers import _empty_state

_SKILL = "Stable composer skill prefix.\n" * 80


@pytest.fixture(autouse=True)
def forbid_provider_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    async def forbidden(**kwargs: Any) -> None:
        raise AssertionError("Advisor cache controls must replace the provider transport")

    monkeypatch.setattr(litellm, "acompletion", forbidden)


def _owner(tmp_path: Path, model: str, *, skill: str = _SKILL) -> AdvisorCheckpointOwner:
    settings = WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=180.0,
        composer_rate_limit_per_minute=30,
        shareable_link_signing_key=b"\x00" * 32,
        composer_model="openai/gpt-5.5",
        composer_advisor_model=model,
    )
    return AdvisorCheckpointOwner(
        settings=settings,
        composer_skill_text=skill,
        advisor_endpoint_base_url=None,
        advisor_endpoint_api_key=None,
        sessions_service=None,
        chargeable_admission=ComposerChargeableAdmission(None),
    )


def _arguments(trigger: str) -> AdvisorContextRequest:
    return advisor_request(
        trigger="proactive_security_safety" if trigger == "reactive" else trigger, problem_summary="Inspect the actual candidate."
    )


def _transport(monkeypatch: pytest.MonkeyPatch, *, creation: int = 0, read: int = 0) -> list[dict[str, Any]]:
    requests: list[dict[str, Any]] = []

    async def completion(**kwargs: Any) -> ModelResponse:
        evidence = kwargs.pop("prompt_guard_evidence")
        kwargs["messages"] = evidence.for_transport(kwargs["messages"])
        await admit_provider_attempt(model=kwargs["model"])
        requests.append(copy.deepcopy(kwargs))
        return ModelResponse(
            id="native-request-canary",
            model=kwargs["model"],
            choices=[{"message": {"role": "assistant", "content": "Actual provider advice.", "tool_calls": None}}],
            usage=Usage(
                prompt_tokens=100,
                completion_tokens=5,
                total_tokens=105,
                cache_creation_input_tokens=creation,
                cache_read_input_tokens=read,
                cost=0.012,
            ),
        )

    monkeypatch.setattr(provider_gateway, "_litellm_acompletion", completion)
    return requests


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["hint", "publication"])
async def test_advisor_discovery_delivery_matches_empty_offer_and_recorded_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    request = "Review the available CSV source."
    state = _empty_state()
    evidence = TurnEvidence(
        session_id=None,
        session_operation_context=None,
        request_id="request",
        request=request,
        initial_state_id=None,
        initial_state=state,
    )
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    view = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    schema = execute_tool("get_plugin_schema", {"plugin_type": "source", "name": "csv"}, state, view, plugin_snapshot=snapshot)
    result = admit_discovery_result("get_plugin_schema", schema)
    original = serialize_admitted_discovery_result(result)
    evidence.transcript.observe_messages(
        [
            ToolResultMessage(
                "csv-schema",
                original,
                tool_result_content_parts(result, original),
                ToolResultOrigin("get_plugin_schema", ToolResultVariant.COMPLETED),
            )
        ]
    )
    publication = evidence.review_candidate(candidate="CSV is available.", request=request, current_state=state)
    assert publication.transcript is not None
    binding = (publication.binding, publication.semantic_repair_key, publication.transcript.binding)
    full_review = publication.payload_json
    if mode == "hint":
        arguments = advisor_request(
            trigger="proactive_security_safety", problem_summary="Inspect the actual candidate.", advisor_transcript=publication.transcript
        )
    else:
        arguments = advisor_request(
            trigger=ADVISOR_TRIGGER_DETERMINISTIC_END, problem_summary="Inspect the actual candidate.", publication_review=publication
        )
    requests = _transport(monkeypatch)
    recorder = BufferingRecorder()
    await _owner(tmp_path, "openai/gpt-4.1")._call_advisor_with_audit(arguments, recorder=recorder, structured_output=mode == "publication")
    (sent,) = requests
    assert not sent.get("tools")
    (call,) = recorder.llm_calls
    assert call.private_request is not None and call.private_request.canonical is not None
    assert json.loads(call.private_request.canonical)["messages"] == sent["messages"]
    assert call.messages_hash == stable_hash(sent["messages"])
    assert call.tools_spec_hash is None
    delivered = json.loads(_section(sent["messages"][1]["content"], _TRANSCRIPT_HEADER))
    (event,) = delivered["events"]
    csv = json.loads(event["content"])["data"]
    stored_csv = json.loads(original)["data"]
    assert csv["name"] == stored_csv["name"] == "csv"
    assert any(hint["requires_tools"] for hint in stored_csv["composer_hints"])
    assert csv["composer_hints"]
    assert csv["composer_hints"] == [hint["text"] for hint in stored_csv["composer_hints"] if not hint["requires_tools"]]
    after = evidence.review_candidate(candidate="CSV is available.", request=request, current_state=state)
    assert after.transcript is not None
    assert (after.binding, after.semantic_repair_key, after.transcript.binding) == binding
    assert after.payload_json == full_review
    assert after.transcript.provider_json == publication.transcript.provider_json


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "anthropic/claude-opus-5-5",
        "claude-opus-5-5",
        "bedrock/anthropic.claude-opus-4-6-v1",
        "vertex_ai/claude-opus-4-6",
        "openrouter/anthropic/claude-opus-4.6",
    ],
)
async def test_advisor_reuses_only_skill_prefix_across_early_and_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
) -> None:
    owner = _owner(tmp_path, model)
    requests = _transport(monkeypatch)
    for trigger in (ADVISOR_TRIGGER_DETERMINISTIC_EARLY, ADVISOR_TRIGGER_DETERMINISTIC_END):
        await owner._call_advisor_with_audit(_arguments(trigger), recorder=BufferingRecorder(), structured_output=True)

    prefixes = []
    for request, trigger in zip(requests, (ADVISOR_TRIGGER_DETERMINISTIC_EARLY, ADVISOR_TRIGGER_DETERMINISTIC_END), strict=True):
        messages = request["messages"]
        content = messages[0]["content"]
        assert type(content) is list, "Advisor must expose a stable cacheable skill block"
        assert content == [
            {"type": "text", "text": _SKILL, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "\n\n" + advisor_context.advisor_system_instructions_for_trigger(trigger)},
        ]
        assert "".join(block["text"] for block in content) == _SKILL + "\n\n" + advisor_context.advisor_system_instructions_for_trigger(
            trigger
        )
        assert messages[1] == {"role": "user", "content": advisor_context.build_advisor_user_message(_arguments(trigger))}
        assert "cache_control" not in messages[0] and "cache_control" not in messages[1]
        assert "tools" not in request
        wire = AnthropicConfig().transform_request(
            model="claude-opus-5-5", messages=copy.deepcopy(messages), optional_params={"max_tokens": 8192}, litellm_params={}, headers={}
        )
        wire_system = wire["system"]
        assert wire_system == content
        prefixes.append(wire_system[0])
    assert prefixes[0] == prefixes[1]
    assert requests[0]["messages"][0]["content"][1] != requests[1]["messages"][0]["content"][1]
    assert requests[0]["response_format"] != requests[1]["response_format"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openai/gpt-4.1", "openrouter/deepseek/deepseek-v4", "azure/gpt-4.1", "vertex_ai/gemini-2.5-pro"])
async def test_non_anthropic_advisor_request_preserves_original_string(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
) -> None:
    owner = _owner(tmp_path, model)
    requests = _transport(monkeypatch)
    await owner._call_advisor_with_audit(_arguments("reactive"), recorder=BufferingRecorder())
    assert requests[0]["messages"] == [
        {"role": "system", "content": _SKILL + "\n\n" + advisor_context.advisor_system_instructions_for_trigger("reactive")},
        {"role": "user", "content": advisor_context.build_advisor_user_message(_arguments("reactive"))},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("creation", "read"), [(2000, 0), (0, 2000)])
async def test_marked_payload_native_usage_and_continuation_cost_are_retained(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    creation: int,
    read: int,
) -> None:
    owner = _owner(tmp_path, "anthropic/claude-opus-5-5")
    requests = _transport(monkeypatch, creation=creation, read=read)
    recorder = BufferingRecorder()
    budget = PlannerContinuationBudget(
        policy=PlannerBudgetPolicy(5, 100000, 8192, Decimal("1")),
        session_id="session",
        request_id="request",
        request_hash=stable_hash("request"),
        provider_owner=None,
        evidence_owner=None,
        deadline=time.monotonic() + 60,
        reserved_calls=1,
        validated_cost=Decimal("0"),
        unknown_cost_calls=0,
    )
    service = MagicMock(spec=SessionServiceProtocol)
    service.begin_provider_attempt.return_value = ProviderAttempt("actual-admitted-attempt", datetime.now(UTC))
    service.finish_provider_attempt.return_value = None
    context = SessionOperationContext(
        fence=SessionOperationFence(session_id="session", operation_id="operation", lease_token="unit-lease", operation_epoch=1),
        operation_kind=SessionOperationKind.COMPOSE,
    )
    with composer_quota_scope(service, context):
        guidance, metadata = await owner._call_advisor_with_audit(_arguments("reactive"), recorder=recorder, continuation_budget=budget)
    assert guidance == "Actual provider advice."
    assert list(metadata) == ["model", "prompt_tokens", "completion_tokens", "cached_prompt_tokens", "latency_ms"]
    assert list(AdvisorCallMetadata.__annotations__) == list(metadata)
    assert get_type_hints(AdvisorCallMetadata) == {
        "model": str,
        "prompt_tokens": int | None,
        "completion_tokens": int | None,
        "cached_prompt_tokens": int | None,
        "latency_ms": int,
    }
    assert len(recorder.llm_calls) == 1
    call = recorder.llm_calls[0]
    assert call.private_request is not None and call.private_request.disposition == "retained"
    assert json.loads(call.private_request.canonical)["messages"] == requests[0]["messages"]
    assert call.messages_hash == stable_hash(requests[0]["messages"])
    assert call.tools_spec_hash is None
    assert call.cache_creation_input_tokens == creation and call.cache_read_input_tokens == read
    assert call.cached_prompt_tokens is None and metadata["cached_prompt_tokens"] is None
    assert call.provider_cost == 0.012 and budget.validated_cost == Decimal("0.012") and budget.unknown_cost_calls == 0
    assert call.provider_request_id == "native-request-canary"
    assert call.call_id == "actual-admitted-attempt"
    service.begin_provider_attempt.assert_awaited_once()
    service.finish_provider_attempt.assert_awaited_once()
    assert requests[0]["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}


@pytest.mark.asyncio
async def test_empty_skill_is_not_an_empty_cache_breakpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path, "anthropic/claude-opus-5-5", skill="")
    requests = _transport(monkeypatch)
    await owner._call_advisor_with_audit(_arguments("reactive"), recorder=BufferingRecorder())
    assert requests[0]["messages"][0] == {
        "role": "system",
        "content": "\n\n" + advisor_context.advisor_system_instructions_for_trigger("reactive"),
    }
