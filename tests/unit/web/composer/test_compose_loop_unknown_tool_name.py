"""Compose-loop unknown-tool-name routing and Phase 3 call-order pins.

Spec §4.2.6 / §5.7.5: an LLM-hallucinated tool name is Tier-3 input.
The request did not offer the name, so the compose loop refuses the call
before dispatch, records the refusal as an argument error and continues.

Closes plan-review M7 / W3 (Tier-3 quarantine, not Tier-1 crash) and
rev-3 M2 (Phase 3 call-order precondition).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest

from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.canonical import canonical_json
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.catalog.schemas import (
    PluginSchemaInfo,
    PluginSummary,
)
from elspeth.web.composer._compose_loop_carriers import _AdmittedLLMCompletion
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.provider_gateway import _admit_composer_llm_completion
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.service import ComposerAvailability
from elspeth.web.composer.state import (
    CompositionState,
    PipelineMetadata,
)
from elspeth.web.composer.tool_error_payloads import unknown_tool_arguments_redaction
from elspeth.web.config import WebSettings
from tests.helpers.prompt_guard_audit import assert_prompt_guard_wire_payload
from tests.unit.web.composer._helpers import _composer_service_with_session

# ---------------------------------------------------------------------------
# Module-scoped fixtures required for all compose-loop tests in this file.
# These match the autouse fixtures in test_service.py exactly so the service
# sees the same execution environment as the broader unit-test suite.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _composer_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bypass API-key check so tests focus on compose behavior, not credentials."""

    def _available(*, model: str, **_kwargs: object) -> ComposerAvailability:
        return ComposerAvailability(available=True, model=model, provider="test")

    monkeypatch.setattr("elspeth.web.composer.service.compute_availability", _available)


@pytest.fixture(autouse=True)
def _composer_to_thread_test_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run asyncio.to_thread calls through a deterministic test worker thread.

    Prevents local executor hangs from masking composer behavior in tests.
    """

    async def test_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        result: list[Any] = []
        failures: list[BaseException] = []

        def run() -> None:
            try:
                result.append(func(*args, **kwargs))
            except BaseException as exc:
                failures.append(exc)

        worker = threading.Thread(target=run, name="composer-test-worker")
        worker.start()
        while worker.is_alive():
            await asyncio.sleep(0.001)
        worker.join()
        if failures:
            raise failures[0]
        if result:
            return result[0]
        return None

    monkeypatch.setattr("asyncio.to_thread", test_to_thread)


# ---------------------------------------------------------------------------
# Local helpers (mirror test_service.py private helpers; no cross-module reach)
# ---------------------------------------------------------------------------


@dataclass
class _FakeFunction:
    name: str
    arguments: str


@dataclass
class _FakeToolCall:
    id: str
    function: _FakeFunction


@dataclass
class _FakeMessage:
    content: str | None
    tool_calls: list[_FakeToolCall] | None


@dataclass
class _FakeChoice:
    message: _FakeMessage


@dataclass
class _FakeLLMResponse:
    choices: list[_FakeChoice]


def _empty_state() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _mock_catalog() -> MagicMock:
    catalog = MagicMock(spec=CatalogService)
    catalog.list_sources.return_value = [
        PluginSummary(
            name="csv",
            description="CSV source",
            plugin_type="source",
            config_fields=[],
        ),
    ]
    catalog.list_transforms.return_value = [
        PluginSummary(
            name="uppercase",
            description="Uppercase",
            plugin_type="transform",
            config_fields=[],
        ),
    ]
    catalog.list_sinks.return_value = [
        PluginSummary(
            name="csv",
            description="CSV sink",
            plugin_type="sink",
            config_fields=[],
        ),
    ]
    catalog.get_schema.return_value = PluginSchemaInfo(
        name="csv",
        plugin_type="source",
        description="CSV source",
        json_schema={"title": "Config", "properties": {}},
        knob_schema={"fields": []},
    )
    return catalog


def _make_settings(**overrides: Any) -> WebSettings:
    defaults: dict[str, Any] = {
        "data_dir": Path("/data"),
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "shareable_link_signing_key": b"\x00" * 32,
    }
    defaults.update(overrides)
    return WebSettings(**defaults)


def _make_llm_response(
    content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
) -> _AdmittedLLMCompletion:
    fake_tool_calls: list[_FakeToolCall] | None = None
    if tool_calls:
        fake_tool_calls = [
            _FakeToolCall(
                id=tc["id"],
                function=_FakeFunction(
                    name=tc["name"],
                    arguments=json.dumps(tc["arguments"]),
                ),
            )
            for tc in tool_calls
        ]
    message = _FakeMessage(content=content, tool_calls=fake_tool_calls)
    return _admit_composer_llm_completion(_FakeLLMResponse(choices=[_FakeChoice(message=message)]))


# ---------------------------------------------------------------------------
# Test 1: Compose-loop unknown-tool-name audit shape (M7/W3 closure)
# ---------------------------------------------------------------------------


class TestUnknownToolNameComposeLoopAuditShape:
    """Pin the exact audit shape produced when the LLM emits a hallucinated
    tool name through the full compose-loop production code path.

    The refusal is an ARG_ERROR in the ``tool_not_offered`` category. Its
    answer lists the tools of the request and never repeats the received name.
    """

    @pytest.mark.asyncio
    async def test_unknown_tool_name_audit_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Drive the compose loop with a hallucinated tool name; pin the audit shape.

        Asserts:
        1. The invocation records ARG_ERROR in the ``tool_not_offered`` category.
        2. The dispatcher is never reached.
        3. The retained result has ``success=False``.
        4. The answer carries the closed code and the offered names, and
           does not repeat the received name.
        5. The compose loop continues after the unknown-tool-call turn,
            then its concrete clarification question passes the real independent
            END review without inventing a composition-mutation retry.

        """
        import httpx
        import litellm

        from elspeth.web.composer.advisor_audit import ADVISOR_CHECKPOINT_PASS_AUDIT_KIND
        from elspeth.web.composer.prompt_guard import PromptGuardMount
        from elspeth.web.composer.prompt_guard_clients import AzurePromptGuardClient
        from elspeth.web.prompt_guard_config import PromptGuardSettings
        from tests.helpers.advisor_review import parse_advisor_publication_review

        catalog = _mock_catalog()
        primary_guard = PromptGuardSettings(endpoint="https://primary-shield.example.test", subscription_key="offline-primary-shield")
        advisor_guard = PromptGuardSettings(endpoint="https://advisor-shield.example.test", subscription_key="offline-advisor-shield")
        settings = _make_settings(composer_prompt_guard=primary_guard, composer_advisor_prompt_guard=advisor_guard)
        assert settings.composer_prompt_guard_mode == "required"
        shield_requests = []

        def shield_response(request):
            assert request.url.host in {"primary-shield.example.test", "advisor-shield.example.test"}
            payload = json.loads(request.content)
            assert_prompt_guard_wire_payload(payload, user_prompt="Build a pipeline")
            shield_requests.append((request.url.host, payload))
            return httpx.Response(
                200,
                json={
                    "userPromptAnalysis": {"attackDetected": False},
                    "documentsAnalysis": [{"attackDetected": False} for _document in payload["documents"]],
                },
            )

        def mount(guard_settings):
            return PromptGuardMount(AzurePromptGuardClient(guard_settings, http_transport=httpx.MockTransport(shield_response)))

        monkeypatch.setattr("elspeth.web.composer.provider_gateway.build_prompt_guard_mount", mount)
        monkeypatch.setattr("elspeth.web.composer.service.build_prompt_guard_mount", mount)
        service, session_id = _composer_service_with_session(catalog=catalog, settings=settings)
        state = _empty_state()

        # Turn 1: LLM emits a hallucinated (unknown) tool name.
        unknown_tool_call = litellm.ModelResponse(
            model=settings.composer_model,
            choices=[
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_unknown",
                                "type": "function",
                                "function": {"name": "this_tool_does_not_exist", "arguments": "{}"},
                            }
                        ],
                    },
                }
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 20},
        )
        # Turn 2: the LLM asks its concrete clarification after receiving the
        # unknown-tool failure payload. Independent END reviews that exact reply.
        clarification = litellm.ModelResponse(
            model=settings.composer_model,
            choices=[
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Which data source should the pipeline use?"},
                }
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 20},
        )
        responses = iter((unknown_tool_call, clarification))
        provider_messages: list[list[dict[str, Any]]] = []
        reviews: list[dict[str, Any]] = []

        async def review_clarification(**kwargs: Any) -> Any:
            assert kwargs["model"] == settings.composer_advisor_model
            assert not reviews, "Only one independent END SDK response is supplied"
            review = parse_advisor_publication_review(kwargs["messages"][1]["content"])
            reviews.append(review)
            assert review["candidate_reply"] == "Which data source should the pipeline use?"
            assert review["current_request"] == "Build a pipeline"
            assert review["saved_effects"]["saved_revision_count"] == 0
            assert review["saved_effects"]["net_changed"] is False
            return litellm.ModelResponse(
                model=kwargs["model"],
                choices=[
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "verdict": "CLEAN",
                                    "category": "other",
                                    "steps": [],
                                    "findings": "",
                                    "note": None,
                                    "publication_verdict": "ADMIT",
                                }
                            ),
                        },
                    }
                ],
                usage={"prompt_tokens": 10, "completion_tokens": 20},
            )

        async def scripted_provider(**kwargs):
            if kwargs["model"] == settings.composer_advisor_model:
                return await review_clarification(**kwargs)
            assert kwargs["model"] == settings.composer_model
            # The service extends one shared message list between calls.
            # Snapshot each provider boundary before those later mutations.
            provider_messages.append(deepcopy(kwargs["messages"]))
            assert len(provider_messages) <= 2, "Only the unknown tool and its concrete clarification are supplied"
            return next(responses)

        from elspeth.web.composer import tool_batch

        with (
            patch("litellm.acompletion", side_effect=scripted_provider) as sdk,
            patch.object(tool_batch, "execute_tool", wraps=tool_batch.execute_tool) as dispatched,
        ):
            result = await service.compose("Build a pipeline", [], state, session_id=session_id)

        # Assert 5: the failed dispatch reaches the next provider call, whose
        # concrete clarification is admitted by the real independent END review.
        assert len(provider_messages) == 2
        assert sdk.await_count == 3
        assert {host for host, _payload in shield_requests} == {"primary-shield.example.test", "advisor-shield.example.test"}
        assert result.repair_turns_used == 0
        assert len(reviews) == 1
        assert "Which data source should the pipeline use?" in result.message
        assert any(message["role"] == "tool" and message["tool_call_id"] == "call_unknown" for message in provider_messages[1])

        # Find the invocation for the hallucinated tool name.
        unknown_invocations = [inv for inv in result.tool_invocations if inv.tool_name == "this_tool_does_not_exist"]
        assert len(unknown_invocations) == 1, (
            f"Expected exactly one invocation for 'this_tool_does_not_exist', "
            f"got {len(unknown_invocations)}. All invocations: "
            f"{[inv.tool_name for inv in result.tool_invocations]}"
        )
        invocation = unknown_invocations[0]

        assert invocation.status is ComposerToolStatus.ARG_ERROR
        assert invocation.error_category is ToolArgumentErrorCategory.TOOL_NOT_OFFERED
        assert invocation.version_after is None
        assert dispatched.call_count == 0

        # Assert 3 + 4: parse result_canonical and check the refusal answer.
        assert invocation.result_canonical is not None
        payload = json.loads(invocation.result_canonical)
        assert set(payload) == {"success", "error_code", "error", "repair_instruction"}
        assert payload["success"] is False and payload["error_code"] == "tool_not_offered"
        assert "set_pipeline" in payload["repair_instruction"]
        assert "this_tool_does_not_exist" not in invocation.result_canonical
        assert json.loads(invocation.arguments_canonical) == {"_redaction_status": "tool_not_offered"}
        stored = await service._require_sessions_service().get_messages(UUID(session_id), limit=None)
        passes = [
            row.tool_calls[0]["pass"]
            for row in stored
            if row.role == "audit" and row.tool_calls and row.tool_calls[0]["_kind"] == ADVISOR_CHECKPOINT_PASS_AUDIT_KIND
        ]
        assert len(passes) == 1
        assert passes[0]["phase"] == "end" and passes[0]["source"] == "model"
        assert passes[0]["publication_verdict"] == "ADMIT" and passes[0]["first_attempt_accepted"] is True
        assert passes[0]["provider_attempts"] == 1
        assert type(passes[0]["publication_binding"]) is str and len(passes[0]["publication_binding"]) == 64


# ---------------------------------------------------------------------------
# Test 2: Phase 3 call-order pin (rev-3 M2 closure)
# ---------------------------------------------------------------------------


def test_unknown_tool_audit_projection_uses_value_free_sentinels() -> None:
    canary = "UNKNOWN_TOOL_AUDIT_CANARY_7f4d43"
    arguments_canonical = canonical_json({"password": canary})
    result_canonical = canonical_json(
        {
            "success": False,
            "data": {"error": "Unknown tool: hallucinated_tool", "echo": canary},
        }
    )
    now = datetime.now(UTC)
    invocation = ComposerToolInvocation(
        tool_call_id="call_unknown_projection",
        tool_name="hallucinated_tool",
        arguments_canonical=arguments_canonical,
        arguments_hash=hashlib.sha256(arguments_canonical.encode()).hexdigest(),
        result_canonical=result_canonical,
        result_hash=hashlib.sha256(result_canonical.encode()).hexdigest(),
        status=ComposerToolStatus.FAILED,
        error_class=None,
        error_message=None,
        version_before=0,
        version_after=0,
        started_at=now,
        finished_at=now,
        latency_ms=0,
        actor="composer-web:test",
    )

    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    persisted = json.dumps({"content": content, "envelope": envelope}, sort_keys=True)

    assert canary not in persisted
    assert "password" not in persisted
    persisted_invocation = envelope["invocation"]
    assert isinstance(persisted_invocation, dict)
    assert persisted_invocation["arguments_canonical"].encode("utf-8") == b'{"_redaction_status":"unknown_tool"}'
    expected_response = b'{"_redaction_status":"unknown_tool","data":{"error":"Unknown tool"},"success":false}'
    assert content.encode("utf-8") == expected_response
    assert persisted_invocation["result_canonical"].encode("utf-8") == expected_response


def test_unknown_tool_arguments_redaction_increments_telemetry() -> None:
    telemetry = NoopRedactionTelemetry()
    projected = unknown_tool_arguments_redaction(telemetry=telemetry)

    assert canonical_json(projected.to_wire()).encode("utf-8") == b'{"_redaction_status":"unknown_tool"}'
    assert telemetry.unknown_tool_redacted_count == 1


def test_redact_tool_call_arguments_raises_for_unknown_tool() -> None:
    """Phase 3 contract pin: ``redact_tool_call_arguments`` must NOT be
    called for a tool name that is not in MANIFEST.

    The compose loop's existing unknown-tool check (``tools.py:5731`` ->
    ``_failure_result`` with ``Unknown tool: {name}``) MUST fire BEFORE
    the redaction layer.

    If Phase 3 inverts this ordering (redact-then-check), an
    LLM-hallucinated tool name will be silently converted from a
    graceful Tier-3 dispatcher fall-through into a Tier-1
    :class:`AuditIntegrityError` crash. This test asserts that
    :func:`redact_tool_call_arguments` fails loudly when called out of
    order, so Phase 3's call site is mechanically constrained — any
    refactor that inverts the order trips this pin in CI rather than at
    runtime under a hallucinated tool name. Closes rev-3 M2 / rev-4 M2.

    The error message MUST cite the missing tool name so Phase 3
    implementers see the contract violation in stack traces (the
    quoted form from the ``{tool_name!r}`` formatter contains the
    name as a substring).
    """
    with pytest.raises(AuditIntegrityError) as excinfo:
        redact_tool_call_arguments(
            tool_name="nonexistent_tool_name_for_call_order_pin",
            arguments={},
            telemetry=NoopRedactionTelemetry(),
        )
    assert "nonexistent_tool_name_for_call_order_pin" in str(excinfo.value)
