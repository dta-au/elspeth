from __future__ import annotations

from contextlib import closing
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest
from tests.fixtures.factories import make_context
from tests.fixtures.mock_audit import mock_item_audit_authority
from tests.unit.plugins.transforms.aws.test_guardrails_client import (
    FakeExecution,
)
from tests.unit.plugins.transforms.aws.test_guardrails_client import (
    response as guardrail_response,
)

from elspeth.contracts import Determinism, RunMode, limiter_wait
from elspeth.contracts.call_mode import CallModeSession
from elspeth.contracts.config import RuntimeRateLimitConfig
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitInterrupted
from elspeth.contracts.plugin_capabilities import ControlRole, PluginCapability, WebConfigAuthority
from elspeth.core.config import RateLimitSettings
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.plugins.infrastructure.clients import base as client_base
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.infrastructure.row_time_limit import RowTimeLimit
from elspeth.plugins.transforms.aws.bedrock_content_safety import AWSBedrockContentSafety
from elspeth.plugins.transforms.aws.bedrock_prompt_shield import AWSBedrockPromptShield
from elspeth.plugins.transforms.aws.guardrails_client import (
    BedrockGuardrailsClient,
    GuardrailDecision,
    GuardrailResponseError,
    GuardrailServiceError,
    GuardrailUsage,
)
from elspeth.plugins.transforms.aws.replay_sdk import DeferredAWSClient, ReplayOnlySDK
from elspeth.testing import make_pipeline_row

type BedrockSafetyTransform = AWSBedrockPromptShield | AWSBedrockContentSafety
type BedrockSafetyTransformType = type[AWSBedrockPromptShield] | type[AWSBedrockContentSafety]


def _config(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "guardrail_identifier": "privateguardrail",
        "guardrail_version": "7",
        "region": "us-east-1",
        "fields": ["prompt"],
        "schema": {"mode": "observed"},
    }
    values.update(overrides)
    return values


def _decision(*, detected: bool = False, intervened: bool = False) -> GuardrailDecision:
    return GuardrailDecision(
        detected=detected,
        intervened=intervened,
        matched_filters=("PROMPT_ATTACK",) if detected else (),
        usage=GuardrailUsage((("contentPolicyUnits", 1),)),
        request_id="request-1",
    )


def _started_transform(config: dict[str, object] | None = None) -> tuple[AWSBedrockPromptShield, Any]:
    transform = AWSBedrockPromptShield(config or _config())
    transform._sdk_client = object()
    context = make_context(landscape=FakeExecution(), **mock_item_audit_authority())
    transform.on_start(context)
    return transform, context


def _started_safety_transform(
    plugin_type: BedrockSafetyTransformType,
    *,
    row_deadline_seconds: int = 300,
    state_id: str = "state-123",
) -> tuple[BedrockSafetyTransform, Any]:
    config = _config(fields=["text"], row_deadline_seconds=row_deadline_seconds)
    if plugin_type is AWSBedrockContentSafety:
        config["source"] = "OUTPUT"
    transform = plugin_type(config)
    transform._sdk_client = object()
    context = make_context(state_id=state_id, landscape=FakeExecution(), **mock_item_audit_authority())
    transform.on_start(context)
    return transform, context


def _safe_decision() -> GuardrailDecision:
    return GuardrailDecision(
        detected=False,
        intervened=False,
        matched_filters=(),
        usage=GuardrailUsage((("contentPolicyUnits", 1),)),
        request_id="request-1",
    )


@pytest.mark.parametrize("plugin_type", [AWSBedrockPromptShield, AWSBedrockContentSafety])
@pytest.mark.parametrize(
    ("length", "expected_calls"),
    [
        pytest.param(9_999, 1, id="below-limit"),
        pytest.param(10_000, 1, id="at-limit"),
        pytest.param(10_001, 2, id="over-limit"),
        pytest.param(100_000, 11, id="one-hundred-thousand"),
    ],
)
def test_bedrock_safety_parts_preserve_long_text(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: BedrockSafetyTransformType,
    length: int,
    expected_calls: int,
) -> None:
    transform, context = _started_safety_transform(plugin_type)
    submitted: list[str] = []

    def apply(_client: BedrockGuardrailsClient, **kwargs: object) -> GuardrailDecision:
        submitted.append(str(kwargs["text"]))
        return _safe_decision()

    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)
    text = "x" * length

    result = transform.process(make_pipeline_row({"text": text}), context)

    assert result.status == "success"
    assert len(submitted) == expected_calls
    assert all(len(part) <= 10_000 for part in submitted)
    assert submitted[0] + "".join(part[1_000:] for part in submitted[1:]) == text


@pytest.mark.parametrize("plugin_type", [AWSBedrockPromptShield, AWSBedrockContentSafety])
def test_bedrock_long_text_records_one_audited_call_per_part(plugin_type: BedrockSafetyTransformType) -> None:
    transform, context = _started_safety_transform(plugin_type, state_id="state-1")

    class SDK:
        def __init__(self) -> None:
            self.requests: list[dict[str, object]] = []

        def apply_guardrail(self, **kwargs: object) -> dict[str, object]:
            self.requests.append(kwargs)
            return guardrail_response(transform._required_filters)

    sdk = SDK()
    transform._sdk_client = sdk

    result = transform.process(make_pipeline_row({"text": "x" * 19_001}), context)

    assert result.status == "success"
    assert len(sdk.requests) == 3
    assert len(context.landscape.calls) == 3


@pytest.mark.parametrize(
    ("plugin_type", "service"),
    [(AWSBedrockPromptShield, "aws_bedrock_prompt_shield"), (AWSBedrockContentSafety, "aws_bedrock_content_safety")],
)
@pytest.mark.parametrize("enabled", [True, False])
def test_guardrail_waits_between_parts_are_outside_row_and_provider_time(
    plugin_type: BedrockSafetyTransformType, service: str, enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    transform = plugin_type(_config(fields=["text"], row_deadline_seconds=1))
    ctx = make_context(state_id="state-1", landscape=FakeExecution(), **mock_item_audit_authority())
    now = 0.0
    events: list[str] = []
    clock = SimpleNamespace(monotonic=lambda: now, perf_counter=lambda: now)
    monkeypatch.setattr(limiter_wait, "time", clock)
    monkeypatch.setattr(client_base, "time", clock)
    transform._monotonic = clock.monotonic

    def acquire() -> None:
        nonlocal now
        events.append("grant")
        now += 10

    def send(**kwargs: object) -> dict[str, Any]:
        nonlocal now
        events.append("send")
        now += 0.125
        return guardrail_response(transform._required_filters)

    transform._sdk_client = Mock(spec_set=["apply_guardrail", "close"], apply_guardrail=send)
    with (
        closing(RateLimitRegistry(RuntimeRateLimitConfig.from_settings(RateLimitSettings(enabled=enabled)))) as registry,
        closing(transform),
    ):
        ctx.rate_limit_registry = registry
        with patch.object(registry.get_limiter(service), "acquire", side_effect=acquire):
            transform.on_start(ctx)
            result = transform.process(make_pipeline_row({"text": "x" * 19001}), ctx)
    assert result.status == "success"
    assert events == (["grant", "send"] if enabled else ["send"]) * 3
    assert [call["limiter_wait_ms"] for call in ctx.landscape.calls] == [10000 if enabled else None] * 3
    assert [call["latency_ms"] for call in ctx.landscape.calls] == [125] * 3


@pytest.mark.parametrize("plugin_type", [AWSBedrockPromptShield, AWSBedrockContentSafety])
def test_run_stop_interrupts_a_guardrail_wait_before_dispatch(plugin_type: BedrockSafetyTransformType) -> None:
    class StopOnWait(Event):
        def wait(self, timeout: float | None = None) -> bool:
            self.set()
            return super().wait(timeout)

    stop = StopOnWait()
    transform = plugin_type(_config(fields=["text"]))
    sdk = Mock(spec_set=["apply_guardrail", "close"])
    sdk.apply_guardrail.return_value = guardrail_response(transform._required_filters)
    transform._sdk_client = sdk
    ctx = make_context(state_id="state-1", landscape=FakeExecution(), **mock_item_audit_authority())
    settings = RateLimitSettings(default_limiter_wait_seconds=10)
    with closing(RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings))) as registry, closing(transform):
        ctx.rate_limit_registry = registry.for_run(stop)
        transform.on_start(ctx)
        with patch.object(registry.get_limiter(transform.name), "_attempt", return_value=False), pytest.raises(LimiterWaitInterrupted):
            transform.process(make_pipeline_row({"text": "one"}), ctx)
    assert stop.is_set()
    sdk.apply_guardrail.assert_not_called()
    assert ctx.landscape.calls == []


def test_guardrail_verify_admission_precedes_the_token() -> None:
    transform = AWSBedrockPromptShield(_config())
    sdk = Mock(spec_set=["apply_guardrail", "close"])
    transform._sdk_client = sdk
    ctx = make_context(state_id="state-1", landscape=FakeExecution(), **mock_item_audit_authority())
    ctx.run_mode = RunMode.VERIFY
    ctx.rate_limit_registry = registry = Mock(spec_set=RateLimitRegistry)
    ctx.call_mode_session = session = Mock(spec=CallModeSession, mode=RunMode.VERIFY, source_run_id="source")
    session.admit_verify_call.side_effect = AuditIntegrityError("call refused")
    with closing(transform), pytest.raises(AuditIntegrityError, match="call refused"):
        transform.on_start(ctx)
        transform.process(make_pipeline_row({"prompt": "one"}), ctx)
    session.admit_verify_call.assert_called_once()
    registry.get_limiter.return_value.acquire.assert_not_called()
    sdk.apply_guardrail.assert_not_called()


@pytest.mark.parametrize("plugin_type", [AWSBedrockPromptShield, AWSBedrockContentSafety])
def test_bedrock_safety_counts_non_bmp_code_points_without_changing_them(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: BedrockSafetyTransformType,
) -> None:
    transform, context = _started_safety_transform(plugin_type)
    submitted: list[str] = []

    def apply(_client: BedrockGuardrailsClient, **kwargs: object) -> GuardrailDecision:
        submitted.append(str(kwargs["text"]))
        return _safe_decision()

    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)
    text = "\U00010000" * 10_001

    result = transform.process(make_pipeline_row({"text": text}), context)

    assert result.status == "success"
    assert [len(part) for part in submitted] == [10_000, 1_001]
    assert submitted[0] + submitted[1][1_000:] == text


@pytest.mark.parametrize("plugin_type", [AWSBedrockPromptShield, AWSBedrockContentSafety])
@pytest.mark.parametrize("bad_part", [1, 2, 3], ids=["first", "middle", "last"])
def test_bedrock_safety_stops_at_the_first_bad_part(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: BedrockSafetyTransformType,
    bad_part: int,
) -> None:
    transform, context = _started_safety_transform(plugin_type)
    calls = 0

    def apply(_client: BedrockGuardrailsClient, **_kwargs: object) -> GuardrailDecision:
        nonlocal calls
        calls += 1
        return GuardrailDecision(
            detected=calls == bad_part,
            intervened=calls == bad_part,
            matched_filters=(transform._required_filters[0],) if calls == bad_part else (),
            usage=GuardrailUsage((("contentPolicyUnits", 1),)),
            request_id="request-1",
        )

    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)

    result = transform.process(make_pipeline_row({"text": "x" * 19_001}), context)

    assert result.status == "error"
    assert calls == bad_part
    assert result.reason is not None
    assert {key: result.reason[key] for key in ("field", "part_index", "part_count", "part_start", "part_end")} == {
        "field": "text",
        "part_index": bad_part,
        "part_count": 3,
        "part_start": (bad_part - 1) * 9_000,
        "part_end": min((bad_part - 1) * 9_000 + 10_000, 19_001),
    }


@pytest.mark.parametrize("plugin_type", [AWSBedrockPromptShield, AWSBedrockContentSafety])
def test_bedrock_safety_reports_middle_part_service_failure(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: BedrockSafetyTransformType,
) -> None:
    transform, context = _started_safety_transform(plugin_type)
    calls = 0

    def apply(_client: BedrockGuardrailsClient, **_kwargs: object) -> GuardrailDecision:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise GuardrailServiceError(retryable=False)
        return _safe_decision()

    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)

    result = transform.process(make_pipeline_row({"text": "x" * 19_001}), context)

    assert result.status == "error"
    assert calls == 2
    assert result.reason == {
        "reason": "api_call_failed",
        "field": "text",
        "error_type": "service_error",
        "part_index": 2,
        "part_count": 3,
        "part_start": 9_000,
        "part_end": 19_000,
    }


@pytest.mark.parametrize("plugin_type", [AWSBedrockPromptShield, AWSBedrockContentSafety])
def test_bedrock_safety_reports_middle_part_malformed_response(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: BedrockSafetyTransformType,
) -> None:
    transform, context = _started_safety_transform(plugin_type)
    calls = 0

    def apply(_client: BedrockGuardrailsClient, **_kwargs: object) -> GuardrailDecision:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise GuardrailResponseError
        return _safe_decision()

    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)

    result = transform.process(make_pipeline_row({"text": "x" * 19_001}), context)

    assert result.status == "error"
    assert calls == 2
    assert result.reason == {
        "reason": "api_call_failed",
        "field": "text",
        "error_type": "malformed_response",
        "part_index": 2,
        "part_count": 3,
        "part_start": 9_000,
        "part_end": 19_000,
    }


@pytest.mark.parametrize("plugin_type", [AWSBedrockPromptShield, AWSBedrockContentSafety])
def test_many_bedrock_parts_stop_at_row_timeout_without_resending(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: BedrockSafetyTransformType,
) -> None:
    transform, context = _started_safety_transform(plugin_type, row_deadline_seconds=10)
    clock = 0.0
    calls = 0
    confirmed: list[dict[str, object]] = []

    def apply(_client: BedrockGuardrailsClient, **_kwargs: object) -> GuardrailDecision:
        nonlocal calls, clock
        calls += 1
        if calls == 5:
            clock = 11.0
        return _safe_decision()

    transform._monotonic = lambda: clock
    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)

    def confirm(_limit: RowTimeLimit, outcome: TransformResult) -> TransformResult:
        assert outcome.reason is not None
        confirmed.append(dict(outcome.reason))
        return outcome

    monkeypatch.setattr(RowTimeLimit, "confirm", confirm)

    result = transform.process(make_pipeline_row({"text": "x" * 100_000}), context)

    assert result.status == "error"
    assert not result.retryable
    assert calls == 5
    assert result.reason is not None
    assert result.reason["reason"] == "retry_timeout"
    assert result.reason["error_type"] == "row_deadline_exceeded"
    assert confirmed == [result.reason]
    assert {key: result.reason[key] for key in ("field", "part_index", "part_count", "part_start", "part_end")} == {
        "field": "text",
        "part_index": 6,
        "part_count": 11,
        "part_start": 45_000,
        "part_end": 55_000,
    }


def test_replay_start_constructs_no_bedrock_client(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden_build(_region: str) -> object:
        raise AssertionError("Bedrock client constructed in replay")

    monkeypatch.setattr("elspeth.plugins.transforms.aws._guardrail_transform.build_bedrock_runtime_client", forbidden_build)
    transform = AWSBedrockPromptShield(_config())
    ctx = SimpleNamespace(
        landscape=object(),
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        run_mode=RunMode.REPLAY,
    )
    transform.on_start(ctx)
    assert isinstance(transform._sdk_client, ReplayOnlySDK)
    transform.close()


def test_verify_start_defers_bedrock_client_until_admitted_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden_build(_region: str) -> object:
        raise AssertionError("Bedrock client constructed before verify admission")

    monkeypatch.setattr("elspeth.plugins.transforms.aws._guardrail_transform.build_bedrock_runtime_client", forbidden_build)
    transform = AWSBedrockPromptShield(_config())
    ctx = SimpleNamespace(
        landscape=object(), run_id="run-1", telemetry_emit=lambda _event: None, run_mode=RunMode.VERIFY, rate_limit_registry=None
    )
    transform.on_start(ctx)
    assert isinstance(transform._sdk_client, DeferredAWSClient)
    transform.close()


def test_prompt_shield_config_requires_closed_private_binding() -> None:
    for missing in ("guardrail_identifier", "guardrail_version", "region", "fields", "schema"):
        config = _config()
        del config[missing]
        with pytest.raises(PluginConfigError):
            AWSBedrockPromptShield(config)

    for forbidden in ("access_key", "secret_key", "endpoint_url"):
        with pytest.raises(PluginConfigError):
            AWSBedrockPromptShield(_config(**{forbidden: "forbidden"}))


def test_prompt_shield_declares_operator_profiled_blocking_capability() -> None:
    declaration = next(iter(AWSBedrockPromptShield.policy_capabilities))

    assert AWSBedrockPromptShield.determinism is Determinism.EXTERNAL_CALL
    assert AWSBedrockPromptShield.web_config_authority is WebConfigAuthority.OPERATOR_PROFILED
    assert declaration.capability is PluginCapability.PROMPT_SHIELD
    assert declaration.control_role is ControlRole.INPUT
    assert declaration.blocks_positive_detection is True
    assert AWSBedrockPromptShield.get_agent_assistance() is not None


def test_prompt_shield_passes_original_row_only_when_explicitly_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    transform, context = _started_transform()
    calls: list[dict[str, object]] = []

    def apply(_client: BedrockGuardrailsClient, **kwargs: object) -> GuardrailDecision:
        calls.append(kwargs)
        return _decision()

    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)
    row = make_pipeline_row({"prompt": "safe", "kept": 7})
    result = transform.process(row, context)

    assert result.status == "success"
    assert result.row is not None
    assert result.row.to_dict() == row.to_dict()
    assert calls == [{"text": "safe", "source": "INPUT", "required_filters": ("PROMPT_ATTACK",)}]


@pytest.mark.parametrize("intervened", [False, True])
def test_prompt_shield_blocks_detect_only_and_intervention(monkeypatch: pytest.MonkeyPatch, intervened: bool) -> None:
    transform, context = _started_transform()
    monkeypatch.setattr(
        BedrockGuardrailsClient,
        "apply_guardrail",
        lambda _client, **_kwargs: _decision(detected=True, intervened=intervened),
    )

    result = transform.process(make_pipeline_row({"prompt": "marker"}), context)

    assert result.status == "error"
    assert result.reason == {
        "reason": "prompt_injection_detected",
        "field": "prompt",
        "categories": ["PROMPT_ATTACK"],
        "error_type": "intervened" if intervened else "detect_only",
    }
    assert result.retryable is False


@pytest.mark.parametrize(
    ("row", "reason"),
    [({}, "missing_field"), ({"prompt": b"not-text"}, "non_string_field")],
)
def test_prompt_shield_fails_closed_before_call_for_invalid_fields(
    monkeypatch: pytest.MonkeyPatch,
    row: dict[str, object],
    reason: str,
) -> None:
    transform, context = _started_transform()
    called = False

    def apply(_client: BedrockGuardrailsClient, **_kwargs: object) -> GuardrailDecision:
        nonlocal called
        called = True
        return _decision()

    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)
    result = transform.process(make_pipeline_row(row), context)

    assert result.status == "error"
    assert result.reason is not None and result.reason["reason"] == reason
    assert called is False


def test_prompt_shield_evaluates_every_field_and_stops_on_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    transform, context = _started_transform(_config(fields=["first", "second", "third"]))
    calls: list[str] = []

    def apply(_client: BedrockGuardrailsClient, **kwargs: object) -> GuardrailDecision:
        text = str(kwargs["text"])
        calls.append(text)
        return _decision(detected=text == "blocked")

    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)
    result = transform.process(
        make_pipeline_row({"first": "safe", "second": "blocked", "third": "not-called"}),
        context,
    )

    assert result.status == "error"
    assert calls == ["safe", "blocked"]


@pytest.mark.parametrize(
    "failure",
    # A retryable failure is raised for engine retry (AWS review 2026-11-13 #4);
    # only a terminal one becomes a sanitized row error.
    [GuardrailServiceError(retryable=False)],
)
def test_prompt_shield_sanitizes_provider_failures(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    transform, context = _started_transform()

    def apply(_client: BedrockGuardrailsClient, **_kwargs: object) -> GuardrailDecision:
        raise failure

    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)
    result = transform.process(make_pipeline_row({"prompt": "marker"}), context)

    assert result.status == "error"
    assert result.reason == {
        "reason": "api_call_failed",
        "field": "prompt",
        "error_type": "service_error",
    }
    assert "malformed provider marker" not in repr(result)
