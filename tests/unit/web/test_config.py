"""Tests for WebSettings configuration model."""

from __future__ import annotations

import json
import re
import sys
import types
import typing
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from elspeth.web import config as web_config
from elspeth.web.config import WebSettings
from elspeth.web.deployment_contract import validate_aws_ecs_settings

_REQUIRED_WEB_ENV = {
    "ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS": "15",
    "ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS": "200000",
    "ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS": "10",
    "ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS": "85.0",
    "ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE": "10",
    "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY": "0" * 64,
}


def test_composer_pricing_identities_load_from_environment(required_web_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_WEB__COMPOSER_MODEL", "openai/primary-datazone")
    monkeypatch.setenv("ELSPETH_WEB__COMPOSER_ADVISOR_MODEL", "openai/advisor-datazone")
    monkeypatch.setenv("ELSPETH_WEB__COMPOSER_PRICING_MODEL", "azure/gpt-4o")
    monkeypatch.setenv("ELSPETH_WEB__COMPOSER_ADVISOR_PRICING_MODEL", "azure/gpt-4o-mini")
    settings = web_config.settings_from_env()
    assert settings.composer_model == "openai/primary-datazone"
    assert settings.composer_advisor_model == "openai/advisor-datazone"
    assert settings.composer_pricing_model == "azure/gpt-4o"
    assert settings.composer_advisor_pricing_model == "azure/gpt-4o-mini"


@pytest.mark.parametrize("field", ["composer_pricing_model", "composer_advisor_pricing_model"])
@pytest.mark.parametrize("value", ["", " ", "\t"])
def test_composer_pricing_identity_rejects_blank(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        _settings(**{field: value})


@pytest.fixture
def required_web_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The five no-default WebSettings fields, supplied by the test, not by an operator's .env.

    `settings_from_env` reads only the process environment; locally
    pytest-dotenv loads the maintainer's untracked `.env`, which carried these
    five values, so every `settings_from_env` test passed here and failed in
    CI with "5 validation errors ... Field required" (elspeth-bc97e06221 B2).
    """
    for name, value in _REQUIRED_WEB_ENV.items():
        monkeypatch.setenv(name, value)


def test_playwright_local_backend_secret_key_satisfies_non_pytest_guard() -> None:
    """The Playwright-managed backend runs outside pytest and needs a 32-byte key."""
    config_path = Path(__file__).parents[3] / "src/elspeth/web/frontend/playwright.config.ts"
    match = re.search(r'ELSPETH_WEB__secret_key:\s*"([^"]+)"', config_path.read_text(encoding="utf-8"))

    assert match is not None
    assert len(match.group(1).encode("utf-8")) >= 32


class TestWebSettingsValidation:
    """Tests for field validation."""

    def test_unknown_setting_field_rejected(self) -> None:
        with pytest.raises(ValidationError, match="extra"):
            WebSettings(
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
                composer_expose_provder_errors=True,  # type: ignore[call-arg]
            )

    def test_bedrock_guardrail_settings_round_trip_without_repr_leak(self) -> None:
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
            bedrock_guardrail_profiles=(
                {
                    "alias": "prompt-default",
                    "plugin": "aws_bedrock_prompt_shield",
                    "guardrail_identifier": "privateguardrail",
                    "guardrail_version": "7",
                    "region": "us-east-1",
                },
            ),
        )

        assert settings.bedrock_guardrail_profiles[0].alias == "prompt-default"
        assert "privateguardrail" not in repr(settings)

    def test_invalid_auth_provider_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                auth_provider="invalid",
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_invalid_auth_provider_kerberos_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                auth_provider="kerberos",
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_port_zero_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                port=0,
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_port_negative_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                port=-1,
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_port_above_65535_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                port=65536,
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_composer_max_composition_turns_zero_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                composer_max_composition_turns=0,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_composer_max_discovery_turns_zero_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=0,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_composer_runtime_preflight_timeout_defaults_to_60_seconds(self) -> None:
        # Raised from 5 s: file-backed prompts make preflight read and verify
        # session blob bytes, and staging hit the old default doing so.
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        assert settings.composer_runtime_preflight_timeout_seconds == 60.0

    def test_composer_max_tool_calls_per_turn_defaults_to_16(self) -> None:
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.composer_max_tool_calls_per_turn == 16

    def test_pipeline_planner_budgets_are_explicit_and_validated(self) -> None:
        base = {
            "composer_max_composition_turns": 15,
            "composer_context_max_prompt_tokens": 200_000,
            "composer_max_discovery_turns": 10,
            "composer_timeout_seconds": 85.0,
            "composer_rate_limit_per_minute": 10,
            "shareable_link_signing_key": b"\x00" * 32,
        }

        settings = WebSettings(**base)
        assert settings.composer_planner_max_provider_calls > 0
        assert settings.composer_planner_max_request_bytes > 0
        assert settings.composer_planner_max_completion_tokens > 0
        assert settings.composer_planner_max_cumulative_provider_cost == Decimal("5.00")
        assert settings.composer_planner_repair_budget == 2

        for field in (
            "composer_planner_max_provider_calls",
            "composer_planner_max_request_bytes",
            "composer_planner_max_completion_tokens",
        ):
            with pytest.raises(ValidationError):
                WebSettings(**base, **{field: 0})
        with pytest.raises(ValidationError):
            WebSettings(**base, composer_planner_max_cumulative_provider_cost=Decimal("-0.01"))
        with pytest.raises(ValidationError):
            WebSettings(**base, composer_planner_repair_budget=-1)

    def test_composer_max_tool_calls_per_turn_zero_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_max_tool_calls_per_turn=0,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_composer_timeout_zero_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_async_composer_budget_is_independent_of_transport_headroom(self) -> None:
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=300.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        assert settings.composer_timeout_seconds == 300.0
        assert settings.composer_sync_timeout_seconds == 270.0

    def test_composer_timeout_allows_explicit_larger_transport_ceiling(self) -> None:
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=300.0,
            composer_transport_idle_ceiling_seconds=360.0,
            composer_transport_headroom_seconds=30.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.composer_timeout_seconds == 300.0

    def test_log_json_defaults_off_and_routes_to_configure_logging(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """elspeth-cd98ea9d82 Tier 3: the JSON switch exists, defaults off
        (local journald stays human-readable), and create_app's logging
        helper routes it into the shared configure_logging."""
        from elspeth.web import app as app_module

        assert _settings().log_json is False

        calls: dict[str, Any] = {}
        monkeypatch.setattr(app_module, "configure_logging", lambda **kw: calls.update(kw))
        app_module._configure_web_logging(_settings(log_json=True))
        assert calls == {"json_output": True}

    def test_underfunded_turn_budget_warns_with_fundable_estimate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """elspeth-f159d2394b: a turn budget the wall clock cannot fund is
        disclosed at config time. The acceptance deploy authorised 12+8
        turns on a 120s clock that funded ~6 at the measured per-turn cost
        — 'a budget the system cannot spend is not a budget'. Disclosure,
        not rejection: per-turn cost is workload-dependent, and existing
        configs (including test fixtures) are deliberately turn-generous.
        """
        from unittest.mock import MagicMock

        import structlog

        from elspeth.web import config as config_module

        logger = MagicMock(spec=structlog.stdlib.BoundLogger)
        monkeypatch.setattr(config_module, "_slog", logger)
        settings = WebSettings(
            composer_max_composition_turns=12,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=8,
            composer_timeout_seconds=120.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        # Construction still succeeds — this is disclosure, not a gate.
        assert settings.composer_timeout_seconds == 120.0
        logger.warning.assert_called_once()
        event, kwargs = logger.warning.call_args[0][0], logger.warning.call_args[1]
        assert event == "composer_turn_budget_underfunded"
        assert kwargs["configured_turns"] == 20
        assert kwargs["fundable_turns_estimate"] == 8  # 120s // 15s planning floor

    def test_fundable_turn_budget_does_not_warn(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import MagicMock

        import structlog

        from elspeth.web import config as config_module

        logger = MagicMock(spec=structlog.stdlib.BoundLogger)
        monkeypatch.setattr(config_module, "_slog", logger)
        WebSettings(
            composer_max_composition_turns=3,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=2,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        logger.warning.assert_not_called()

    def test_composer_rate_limit_zero_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=0,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_composer_fields_required_no_defaults(self) -> None:
        """Regression: composer fields must be explicitly configured — no silent defaults."""
        with pytest.raises(ValidationError):
            WebSettings(shareable_link_signing_key=b"\x00" * 32)  # type: ignore[call-arg]  # intentionally omitted to test validation

    def test_composer_model_default_uses_current_openai_frontier_model(self) -> None:
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.composer_model == "gpt-5.5"

    def test_composer_sampling_defaults_to_none_and_probe_enabled(self) -> None:
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.composer_temperature is None
        assert settings.composer_seed is None
        assert settings.composer_boot_probe_enabled is True

    def test_composer_temperature_accepts_in_range_and_rejects_out_of_range(self) -> None:
        base = {
            "composer_max_composition_turns": 15,
            "composer_context_max_prompt_tokens": 200_000,
            "composer_max_discovery_turns": 10,
            "composer_timeout_seconds": 85.0,
            "composer_rate_limit_per_minute": 10,
            "shareable_link_signing_key": b"\x00" * 32,
        }

        assert WebSettings(**base, composer_temperature=0.0).composer_temperature == 0.0
        assert WebSettings(**base, composer_temperature=1.5).composer_temperature == 1.5
        with pytest.raises(ValidationError):
            WebSettings(**base, composer_temperature=2.5)
        with pytest.raises(ValidationError):
            WebSettings(**base, composer_temperature=-0.1)

    def test_composer_seed_accepts_int_and_none(self) -> None:
        base = {
            "composer_max_composition_turns": 15,
            "composer_context_max_prompt_tokens": 200_000,
            "composer_max_discovery_turns": 10,
            "composer_timeout_seconds": 85.0,
            "composer_rate_limit_per_minute": 10,
            "shareable_link_signing_key": b"\x00" * 32,
        }

        assert WebSettings(**base, composer_seed=42).composer_seed == 42
        assert WebSettings(**base, composer_seed=None).composer_seed is None

    def test_max_upload_bytes_zero_rejected(self) -> None:
        with pytest.raises(ValueError):
            WebSettings(
                max_upload_bytes=0,
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_payload_retention_has_no_default(self) -> None:
        assert "payload_store_retention_days" not in _settings().model_dump()

    @pytest.mark.parametrize("value", [90, 1, 0, None, "90"])
    def test_explicit_payload_retention_is_refused(self, value: object) -> None:
        with pytest.raises(ValidationError, match="Remove payload_store_retention_days because this build cannot clean up payloads"):
            _settings(payload_store_retention_days=value)

    def test_payload_retention_environment_is_refused(self, required_web_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
        variable = "ELSPETH_WEB__PAYLOAD_STORE_RETENTION_DAYS"
        monkeypatch.setenv(variable, "90")
        with pytest.raises(RuntimeError, match=f"Remove {variable} because this build cannot clean up payloads"):
            web_config.settings_from_env()


class TestDeploymentSettings:
    def test_defaults_to_default_target_and_auto_state_mode(self) -> None:
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.deployment_target == "default"
        assert settings.deployment_state_mode == "auto"

    @pytest.mark.parametrize(
        "target",
        [
            "default",
            "docker-compose",
            "linux-systemd",
            "aws-ecs",
            "azure-container-apps",
            "kubernetes",
        ],
    )
    def test_accepts_supported_deployment_targets(self, target: str) -> None:
        settings = WebSettings(
            deployment_target=target,
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.deployment_target == target

    @pytest.mark.parametrize("state_mode", ["auto", "sqlite-single", "external-postgresql"])
    def test_accepts_supported_deployment_state_modes(self, state_mode: str) -> None:
        settings = WebSettings(
            deployment_state_mode=state_mode,
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.deployment_state_mode == state_mode

    def test_deployment_literal_aliases_are_exact(self) -> None:
        assert typing.get_args(web_config.DeploymentTarget) == (
            "default",
            "docker-compose",
            "linux-systemd",
            "aws-ecs",
            "azure-container-apps",
            "kubernetes",
        )
        assert typing.get_args(web_config.DeploymentStateMode) == ("auto", "sqlite-single", "external-postgresql")


def _read_service_name(settings: WebSettings) -> str:
    return settings.operator_telemetry_service_name


def _read_environment(settings: WebSettings) -> str:
    return settings.operator_telemetry_environment


class TestOperatorTelemetrySettings:
    def test_local_defaults_remain_prometheus_only(self) -> None:
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.operator_telemetry == "prometheus"
        assert settings.operator_telemetry_service_name == "elspeth-web"
        assert settings.operator_telemetry_environment is None
        assert settings.operator_telemetry_release is None
        assert settings.operator_telemetry_ecs_cluster is None
        assert settings.operator_telemetry_ecs_service is None
        assert settings.operator_telemetry_task_definition_family is None
        assert settings.operator_telemetry_task_definition_revision is None
        assert settings.operator_telemetry_export_interval_seconds == 60
        assert settings.operator_pipeline_telemetry_granularity == "lifecycle"
        assert settings.operator_metrics_bearer_token is None

    def test_operator_metrics_bearer_token_is_masked(self) -> None:
        raw_token = "operator-metrics-token-0123456789abcdef"

        settings = WebSettings(
            operator_metrics_bearer_token=raw_token,
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.operator_metrics_bearer_token is not None
        assert settings.operator_metrics_bearer_token.get_secret_value() == raw_token
        assert raw_token not in repr(settings)

    @pytest.mark.parametrize("raw_token", ["short", "x" * 513, "x" * 31 + " ", "x" * 31 + "ñ"])
    def test_operator_metrics_bearer_token_rejects_weak_or_non_header_safe_values(self, raw_token: str) -> None:
        with pytest.raises(ValidationError, match="operator_metrics_bearer_token"):
            WebSettings(
                operator_metrics_bearer_token=raw_token,
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    @pytest.mark.parametrize(
        ("field", "raw_value"),
        [
            ("operator_telemetry_service_name", "arn:aws:ecs:ap-southeast-2:123456789012:service/elspeth-web"),
            ("operator_telemetry_service_name", "123456789012"),
            ("operator_telemetry_service_name", "elspeth-123456789012-web"),
            ("operator_telemetry_environment", "arn:aws:ecs:ap-southeast-2:123456789012:cluster/production"),
            ("operator_telemetry_environment", "123456789012"),
            ("operator_telemetry_environment", "prod-123456789012-blue"),
        ],
    )
    def test_aws_mode_rejects_arn_and_account_resource_labels(self, field: str, raw_value: str) -> None:
        overrides = {
            "operator_telemetry": "aws-otlp",
            "operator_telemetry_environment": "production",
            field: raw_value,
        }
        with pytest.raises(ValidationError, match=field) as caught:
            WebSettings(
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
                **overrides,  # type: ignore[arg-type]
            )

        assert raw_value not in str(caught.value)

    @pytest.mark.parametrize(
        ("field", "read", "value"),
        [
            pytest.param("operator_telemetry_service_name", _read_service_name, "elspeth-web", id="service-plain"),
            pytest.param("operator_telemetry_service_name", _read_service_name, "orders.api_v2", id="service-dotted"),
            pytest.param("operator_telemetry_service_name", _read_service_name, "s" * 128, id="service-128-char-boundary"),
            pytest.param("operator_telemetry_environment", _read_environment, "production", id="environment-plain"),
            pytest.param("operator_telemetry_environment", _read_environment, "prod-blue", id="environment-hyphenated"),
            pytest.param("operator_telemetry_environment", _read_environment, "e" * 128, id="environment-128-char-boundary"),
        ],
    )
    def test_aws_mode_accepts_safe_resource_labels(self, field: str, read: Callable[[WebSettings], str], value: str) -> None:
        overrides = {
            "operator_telemetry": "aws-otlp",
            "operator_telemetry_environment": "production",
            field: value,
        }
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
            **overrides,  # type: ignore[arg-type]
        )

        assert read(settings) == value

    def test_local_mode_preserves_generic_operator_resource_labels(self) -> None:
        settings = WebSettings(
            operator_telemetry_service_name="team/service:blue",
            operator_telemetry_environment="staging/eu:1",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.operator_telemetry_service_name == "team/service:blue"
        assert settings.operator_telemetry_environment == "staging/eu:1"

    @pytest.mark.parametrize(
        ("overrides", "field"),
        [
            ({"operator_telemetry": "prometheus", "operator_telemetry_environment": "production"}, "operator_telemetry"),
            ({"operator_telemetry": "aws-otlp"}, "operator_telemetry_environment"),
            (
                {
                    "operator_telemetry": "aws-otlp",
                    "operator_telemetry_environment": "production",
                    "operator_telemetry_export_interval_seconds": 0,
                },
                "operator_telemetry_export_interval_seconds",
            ),
            (
                {
                    "operator_telemetry": "aws-otlp",
                    "operator_telemetry_environment": "production",
                    "operator_telemetry_export_interval_seconds": 3601,
                },
                "operator_telemetry_export_interval_seconds",
            ),
            (
                {"operator_telemetry": "aws-otlp", "operator_telemetry_environment": "production", "operator_telemetry_service_name": " "},
                "operator_telemetry_service_name",
            ),
            (
                {"operator_telemetry": "aws-otlp", "operator_telemetry_environment": "production\nsecret"},
                "operator_telemetry_environment",
            ),
            (
                {"operator_telemetry": "aws-otlp", "operator_telemetry_environment": "p" * 129},
                "operator_telemetry_environment",
            ),
        ],
    )
    def test_aws_ecs_rejects_invalid_operator_telemetry(self, overrides: dict[str, object], field: str) -> None:
        contract_only = field == "operator_telemetry" or (field == "operator_telemetry_environment" and field not in overrides)
        if contract_only:
            settings = WebSettings(
                deployment_target="aws-ecs",
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
                **overrides,
            )
            checks = {check.name: check for check in validate_aws_ecs_settings(settings)}
            assert checks[field].ok is False
            return
        with pytest.raises(ValidationError, match=field) as caught:
            WebSettings(
                deployment_target="aws-ecs",
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
                **overrides,
            )

        assert "production\nsecret" not in str(caught.value)
        assert "p" * 129 not in str(caught.value)

    @pytest.mark.parametrize(
        ("field", "raw_value"),
        [
            ("operator_telemetry_release", "arn:aws:ecr:ap-southeast-2:123456789012:repository/elspeth"),
            ("operator_telemetry_ecs_cluster", "arn:aws:ecs:ap-southeast-2:123456789012:cluster/elspeth-production"),
            ("operator_telemetry_ecs_service", "elspeth-123456789012-service"),
            ("operator_telemetry_task_definition_family", "task-definition/elspeth-web"),
            ("operator_telemetry_task_definition_revision", "123456789012"),
        ],
    )
    def test_aws_deployment_identity_rejects_arns_accounts_and_non_names(self, field: str, raw_value: str) -> None:
        with pytest.raises(ValidationError, match=field) as caught:
            WebSettings(
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
                **{field: raw_value},
            )

        assert raw_value not in str(caught.value)

    def test_aws_release_accepts_valid_digest_with_numeric_run(self) -> None:
        digest = "sha256:" + "a" + "123456789012" + ("b" * 51)

        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
            operator_telemetry_release=digest,
        )

        assert settings.operator_telemetry_release == digest

    @pytest.mark.parametrize(
        "field",
        [
            "operator_telemetry_endpoint",
            "operator_telemetry_headers",
            "operator_telemetry_credentials",
            "operator_telemetry_aws_access_key_id",
        ],
    )
    def test_operator_telemetry_has_no_egress_or_credential_settings(self, field: str) -> None:
        with pytest.raises(ValidationError, match="extra") as caught:
            WebSettings(
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
                **{field: "secret-remote-value"},
            )

        assert "secret-remote-value" not in str(caught.value)

    def test_rejects_unknown_value(self) -> None:
        with pytest.raises(
            ValidationError,
            match=("'default', 'docker-compose', 'linux-systemd', 'aws-ecs', 'azure-container-apps' or 'kubernetes'"),
        ):
            WebSettings(
                deployment_target="azure-aca",
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )


class TestWebSettingsDerivedAccessors:
    """Tests for get_landscape_url() and get_payload_store_path()."""

    def test_get_landscape_url_default_derives_from_data_dir(self) -> None:
        settings = WebSettings(
            data_dir=Path("/app/data"),
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        url = settings.get_landscape_url()
        assert url == "sqlite:////app/data/runs/audit.db"

    def test_get_landscape_url_explicit_value_returned(self) -> None:
        settings = WebSettings(
            landscape_url="postgresql://db/audit",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        url = settings.get_landscape_url()
        assert url == "postgresql://db/audit"

    def test_get_payload_store_path_default_derives_from_data_dir(self) -> None:
        settings = WebSettings(
            data_dir=Path("/app/data"),
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        path = settings.get_payload_store_path()
        assert path == Path("/app/data/payloads")

    def test_get_payload_store_path_explicit_value_returned(self) -> None:
        settings = WebSettings(
            payload_store_path=Path("/mnt/payloads"),
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        path = settings.get_payload_store_path()
        assert path == Path("/mnt/payloads")

    def test_default_data_dir_landscape_url(self) -> None:
        """Default data_dir='data' is resolved to an absolute path at
        validation time, so derived URLs are anchored to a fixed
        location regardless of later os.chdir calls."""
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        url = settings.get_landscape_url()
        expected_data_dir = Path("data").resolve()
        assert url == f"sqlite:///{expected_data_dir / 'runs' / 'audit.db'}"

    def test_default_data_dir_payload_store_path(self) -> None:
        """Default data_dir='data' is resolved at validation time;
        payload path inherits that absolute prefix."""
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        path = settings.get_payload_store_path()
        assert path == Path("data").resolve() / "payloads"

    def test_get_session_db_url_default_derives_from_data_dir(self) -> None:
        settings = WebSettings(
            data_dir=Path("/app/data"),
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        url = settings.get_session_db_url()
        assert url == "sqlite:////app/data/sessions.db"

    def test_get_session_db_url_explicit_value_returned(self) -> None:
        settings = WebSettings(
            session_db_url="postgresql://db/sessions",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        url = settings.get_session_db_url()
        assert url == "postgresql://db/sessions"

    def test_default_data_dir_session_db_url(self) -> None:
        """Default data_dir='data' is resolved to an absolute path at
        validation time; session DB URL inherits that prefix."""
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        url = settings.get_session_db_url()
        expected_data_dir = Path("data").resolve()
        assert url == f"sqlite:///{expected_data_dir / 'sessions.db'}"


class TestSecretKeyGuard:
    """Tests for the secret_key production guard validator."""

    def test_default_secret_key_rejected_on_non_local_host(self) -> None:
        with pytest.raises(ValidationError, match="secret_key must be set"):
            WebSettings(
                host="0.0.0.0",
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    def test_default_secret_key_allowed_on_localhost(self) -> None:
        # Should not raise
        settings = WebSettings(
            host="127.0.0.1",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        assert settings.secret_key == "change-me-in-production"

    def test_default_secret_key_allowed_on_localhost_name(self) -> None:
        settings = WebSettings(
            host="localhost",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        assert settings.secret_key == "change-me-in-production"

    def test_default_secret_key_allowed_on_ipv6_loopback(self) -> None:
        settings = WebSettings(
            host="::1",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        assert settings.secret_key == "change-me-in-production"

    def test_default_secret_key_rejected_on_loopback_outside_test_context(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delitem(sys.modules, "pytest", raising=False)
        monkeypatch.delenv("ELSPETH_ENV", raising=False)

        with pytest.raises(ValidationError, match="secret_key must be set"):
            WebSettings(
                host="127.0.0.1",
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\xab\xcd" * 16,
            )

    def test_custom_secret_key_allowed_on_any_host(self) -> None:
        # DC-2 FIX-L: non-loopback hosts also need a non-weak signing key.
        # Uniform-byte placeholders are rejected by the weak-key validator.
        settings = WebSettings(
            host="0.0.0.0",
            secret_key="this-non-loopback-secret-is-long-enough",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\xab\xcd" * 16,
        )
        assert settings.secret_key == "this-non-loopback-secret-is-long-enough"

    def test_short_secret_key_rejected_on_non_local_host(self) -> None:
        with pytest.raises(ValidationError, match="secret_key must be at least 32 bytes"):
            WebSettings(
                host="0.0.0.0",
                secret_key="short-secret",
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\xab\xcd" * 16,
            )

    def test_uniform_byte_secret_key_rejected_on_non_local_host(self) -> None:
        with pytest.raises(ValidationError, match="known-weak uniform-byte"):
            WebSettings(
                host="0.0.0.0",
                secret_key="x" * 32,
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\xab\xcd" * 16,
            )

    def test_short_secret_key_allowed_on_localhost(self) -> None:
        settings = WebSettings(
            host="127.0.0.1",
            secret_key="short-secret",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        assert settings.secret_key == "short-secret"

    @pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
    @pytest.mark.parametrize("secret_key", ["", "   "])
    def test_blank_secret_key_rejected_on_all_hosts(self, host: str, secret_key: str) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            WebSettings(
                host=host,
                secret_key=secret_key,
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )


class TestAuthFieldValidation:
    """Local auth's field rules, and the registry-driven rule for every IdP."""

    def test_local_provider_needs_no_idp_fields(self) -> None:
        """Local auth (the default) must start with no IdP configuration at all."""
        settings = WebSettings(
            auth_provider="local",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        assert settings.auth_provider == "local"

    def test_local_provider_rejects_entra_tenant_id(self) -> None:
        """Local auth must not accept inert Entra configuration.

        ``entra_tenant_id`` is the one provider-specific setting local auth
        still refuses by name. The ``sso_*`` settings are deliberately NOT
        refused under local: a deployment may carry its IdP wiring while
        running local auth, and flipping ``auth_provider`` is then a
        one-variable change rather than a re-plumbing.
        """
        with pytest.raises(ValidationError, match="Local auth does not use entra_tenant_id"):
            WebSettings(
                auth_provider="local",
                entra_tenant_id="a-tenant",
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    @pytest.mark.parametrize(
        "field_name",
        [
            "oidc_issuer",
            "oidc_audience",
            "oidc_client_id",
            "oidc_authorization_endpoint",
            "oidc_token_endpoint",
            "oidc_audience_claim",
        ],
    )
    def test_retired_legacy_oidc_settings_fail_closed_rather_than_being_ignored(self, field_name: str) -> None:
        """A stale task definition must fail at startup, not authenticate differently.

        The legacy browser-bearer path and its six ``oidc_*`` settings were
        deleted (identity sprint step E). An operator upgrading a running
        deployment still has those variables in their task definition, and the
        dangerous outcome is not a crash -- it is a container that starts,
        ignores the issuer it was told to trust, and serves an IdP nobody
        configured. Both the model and the environment reader refuse the name.
        """
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            WebSettings(
                auth_provider="local",
                **{field_name: "https://issuer.example.com"},
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )

    @pytest.mark.usefixtures("required_web_env")
    def test_retired_legacy_oidc_environment_variable_is_refused_by_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The upgrade failure an operator actually meets, named in their own vocabulary."""
        monkeypatch.setenv("ELSPETH_WEB__OIDC_ISSUER", "https://issuer.example.com")

        with pytest.raises(RuntimeError, match="Unknown ELSPETH_WEB__ setting: ELSPETH_WEB__OIDC_ISSUER"):
            web_config.settings_from_env()

    def test_idp_provider_missing_every_required_setting_names_them_all(self) -> None:
        """An unconfigured IdP deployment is refused, and the refusal is a worklist.

        The names come from the profile registry -- the common set every IdP
        needs plus the profile's own -- so this message and readiness cannot
        drift apart into two different answers about what is missing.
        """
        with pytest.raises(ValidationError, match=r"auth_provider='oidc' requires: .*sso_client_id.*sso_issuer"):
            WebSettings(
                auth_provider="oidc",
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )


class TestPathFieldValidation:
    """Tests for path normalization and blank-path rejection."""

    @pytest.mark.parametrize(
        ("field_name", "value"),
        [
            ("data_dir", ""),
            ("data_dir", "   "),
            ("payload_store_path", ""),
            ("payload_store_path", "   "),
        ],
    )
    def test_blank_path_fields_rejected(self, field_name: str, value: str) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            WebSettings(
                **{
                    field_name: value,
                    "composer_max_composition_turns": 15,
                    "composer_context_max_prompt_tokens": 200_000,
                    "composer_max_discovery_turns": 10,
                    "composer_timeout_seconds": 85.0,
                    "composer_rate_limit_per_minute": 10,
                    "shareable_link_signing_key": b"\x00" * 32,
                }
            )

    def test_data_dir_expands_user_home(self) -> None:
        settings = WebSettings(
            data_dir="~/data",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        expected = Path("~/data").expanduser().resolve()
        assert settings.data_dir == expected
        assert settings.data_dir.is_absolute()
        assert settings.get_landscape_url() == f"sqlite:///{expected / 'runs' / 'audit.db'}"
        assert settings.get_session_db_url() == f"sqlite:///{expected / 'sessions.db'}"

    def test_payload_store_path_expands_user_home(self) -> None:
        settings = WebSettings(
            payload_store_path="~/payloads",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        assert settings.get_payload_store_path() == Path("~/payloads").expanduser().resolve()
        assert settings.get_payload_store_path().is_absolute()

    def test_preexisting_payload_symlink_preserves_configured_lexical_path(self, tmp_path: Path) -> None:
        target = tmp_path / "payload-target"
        target.mkdir()
        configured_path = tmp_path / "payload-link"
        configured_path.symlink_to(target, target_is_directory=True)

        settings = WebSettings(
            payload_store_path=configured_path,
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert settings.payload_store_path == configured_path.absolute()
        assert settings.payload_store_path != target.resolve()

    def test_relative_data_dir_resolved_at_validation_immune_to_chdir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The download/preview path-allowlist check used to silently
        depend on the running process CWD: a relative data_dir was
        resolved at every callsite, so a chdir between sink-write and
        download-time would move the allowlist with the process. After
        validation-time resolve(), the data_dir is pinned for the
        process lifetime regardless of later chdir.
        """
        monkeypatch.chdir(tmp_path)
        settings = WebSettings(
            data_dir="data",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        # Captured at validation time, anchored to tmp_path.
        expected = (tmp_path / "data").resolve()
        assert settings.data_dir == expected
        # Now chdir somewhere else — settings.data_dir MUST NOT move.
        other_dir = tmp_path / "elsewhere"
        other_dir.mkdir()
        monkeypatch.chdir(other_dir)
        assert settings.data_dir == expected


class TestServerSecretAllowlistValidation:
    """Tests for server_secret_allowlist field validation."""

    def test_azure_content_safety_key_not_allowlisted_by_default(self) -> None:
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert "AZURE_CONTENT_SAFETY_KEY" not in settings.server_secret_allowlist

    def test_bedrock_credentials_are_allowlisted_by_default(self) -> None:
        settings = WebSettings(
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )

        assert {
            "AWS_BEARER_TOKEN_BEDROCK",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
        } <= set(settings.server_secret_allowlist)

    def test_user_secrets_are_enabled_unless_the_operator_locks_down(self) -> None:
        required = {
            "composer_max_composition_turns": 15,
            "composer_context_max_prompt_tokens": 200_000,
            "composer_max_discovery_turns": 10,
            "composer_timeout_seconds": 85.0,
            "composer_rate_limit_per_minute": 10,
            "shareable_link_signing_key": b"\x00" * 32,
        }

        assert WebSettings(**required).user_secrets_enabled is True
        assert WebSettings(**required, user_secrets_enabled=False).user_secrets_enabled is False

    def test_reserved_elspeth_server_secret_names_rejected(self) -> None:
        with pytest.raises(ValidationError, match="ELSPETH_"):
            WebSettings(
                server_secret_allowlist=("ELSPETH_FINGERPRINT_KEY",),
                composer_max_composition_turns=15,
                composer_context_max_prompt_tokens=200_000,
                composer_max_discovery_turns=10,
                composer_timeout_seconds=85.0,
                composer_rate_limit_per_minute=10,
                shareable_link_signing_key=b"\x00" * 32,
            )


# What EVERY IdP deployment needs, whichever profile is selected: a
# confidential client's credentials, a transaction secret, this container's
# own public origin for the redirect URI, and the compartment and quota an
# activated identity is created with. Stated once, exactly as
# ``_COMMON_IDP_REQUIRED`` states it in the profile registry, so a test that
# means "wired except for X" cannot drift into "wired except for X and two
# things nobody noticed".
_IDP_COMMON_REQUIRED: dict[str, Any] = {
    "sso_client_id": "elspeth",
    "sso_client_secret": "s" * 40,
    "sso_transaction_secret": "t" * 40,
    "public_base_url": "https://elspeth.example.gov.au",
    "compartment_id": "example-compartment",
    "quota_default_tokens_per_day": 100_000,
    "quota_default_storage_bytes": 1_000_000,
}


def _wired_idp(provider: str, **overrides: Any) -> WebSettings:
    """A deployment configured well enough for ``provider`` to complete a login."""
    return _settings(auth_provider=provider, **{**_IDP_COMMON_REQUIRED, **overrides})


class TestAuthFieldValidationContinued:
    """The registry's required and forbidden rules, per profile."""

    def test_oidc_provider_with_every_required_setting_is_accepted(self) -> None:
        """The positive control: a rule that refused every oidc config would pass
        every negative test below and ship a provider nobody can deploy."""
        settings = _wired_idp("oidc", sso_issuer="https://issuer.example.com")

        assert settings.auth_provider == "oidc"
        assert settings.sso_issuer == "https://issuer.example.com"

    def test_oidc_provider_with_only_its_issuer_names_the_common_settings_it_lacks(self) -> None:
        """A profile-specific setting does not excuse the seven every IdP needs."""
        with pytest.raises(ValidationError, match=r"auth_provider='oidc' requires: sso_client_id, .*quota_default_storage_bytes"):
            _settings(auth_provider="oidc", sso_issuer="https://issuer.example.com")

    def test_entra_provider_missing_every_required_setting_raises(self) -> None:
        with pytest.raises(ValidationError, match=r"auth_provider='entra' requires: .*entra_tenant_id"):
            _settings(auth_provider="entra")

    def test_entra_provider_missing_only_its_tenant_id_names_just_that(self) -> None:
        """The refusal is the shortest true worklist, not the whole matrix again."""
        with pytest.raises(ValidationError) as exc_info:
            _wired_idp("entra")

        message = str(exc_info.value)
        assert "auth_provider='entra' requires: entra_tenant_id" in message
        assert "sso_client_id" not in message

    def test_entra_provider_with_every_required_setting_is_accepted(self) -> None:
        settings = _wired_idp("entra", entra_tenant_id="my-tenant-id")

        assert settings.auth_provider == "entra"
        assert settings.entra_tenant_id == "my-tenant-id"

    def test_entra_provider_refuses_an_issuer_it_would_silently_ignore(self) -> None:
        """Entra DERIVES its issuer from the tenant, so accepting ``sso_issuer``
        as well would let two sources of truth disagree about who signs tokens.

        The forbidden set is derived by subtracting what a profile uses from
        the provider-specific settings, so this refusal is not a hand-written
        list that a new setting could be left out of.
        """
        with pytest.raises(ValidationError, match="auth_provider='entra' does not use: sso_issuer"):
            _wired_idp("entra", entra_tenant_id="my-tenant-id", sso_issuer="https://login.microsoftonline.com/t/v2.0")


class TestOIDCIssuerValidation:
    """The issuer must be safe before anything fetches its discovery document.

    ``sso_issuer`` reaches :func:`validate_oidc_issuer` through the profile's
    ``resolve_issuer``, which the endpoint-override validator calls to compute
    the expected origins. A deployment that supplies the break-glass overrides
    therefore has its issuer parsed at config time, and each refusal below
    names the check that failed.
    """

    _ENDPOINTS: typing.ClassVar[dict[str, object]] = {
        "sso_authorization_endpoint": "https://issuer.example.com/oauth2/authorize",
        "sso_token_endpoint": "https://issuer.example.com/oauth2/token",
        "sso_jwks_uri": "https://issuer.example.com/oauth2/keys",
    }

    @pytest.mark.parametrize(
        ("issuer", "check"),
        [
            ("http://issuer.example.com", "HTTPS"),
            ("https://user:pass@issuer.example.com", "no-credentials"),
            ("https://127.0.0.1", "public-literal-IP"),
            ("https://169.254.169.254", "public-literal-IP"),
            ("https://issuer.example.com?tenant=default", "no-query-or-fragment"),
            ("https://issuer.example.com#fragment", "no-query-or-fragment"),
        ],
    )
    def test_oidc_provider_rejects_unsafe_issuer(self, issuer: str, check: str) -> None:
        with pytest.raises(ValidationError, match=f"issuer failed {check} check"):
            _wired_idp("oidc", sso_issuer=issuer, **self._ENDPOINTS)

    def test_oidc_provider_accepts_path_issuer_and_same_origin_endpoints(self) -> None:
        """An issuer may carry a path -- Cognito pools and Keycloak realms do --
        and its endpoints then sit at the origin, not under the path.

        ``sso_issuer`` is stored as the operator typed it, trailing slash and
        all: normalisation belongs to ``resolve_issuer``, which every consumer
        of the issuer goes through, so the setting stays the operator's own
        text rather than a second, silently rewritten answer.
        """
        settings = _wired_idp("oidc", sso_issuer="https://issuer.example.com/tenant/v2.0/", **self._ENDPOINTS)

        assert settings.sso_issuer == "https://issuer.example.com/tenant/v2.0/"
        assert settings.sso_authorization_endpoint == "https://issuer.example.com/oauth2/authorize"
        assert settings.sso_token_endpoint == "https://issuer.example.com/oauth2/token"


class TestOIDCBlankStringRejection:
    """Blank/whitespace-only IdP fields must be rejected at config time.

    A blank is worse than an omission: it satisfies every ``is not None``
    check on the way to a deployment that cannot complete a login, and it is
    exactly the shape an empty environment variable in a task definition
    produces.
    """

    _COGNITO_ISSUER = "https://cognito-idp.ap-southeast-2.amazonaws.com/pool-id"
    _COGNITO_HOSTED_DOMAIN = "https://example.auth.ap-southeast-2.amazoncognito.com"

    def test_oidc_empty_string_issuer_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            _wired_idp("oidc", sso_issuer="")

    def test_oidc_whitespace_issuer_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            _wired_idp("oidc", sso_issuer="   ")

    def test_oidc_empty_client_id_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            _wired_idp("oidc", sso_issuer="https://issuer.example.com", sso_client_id="")

    def test_entra_empty_tenant_id_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            _wired_idp("entra", entra_tenant_id="")

    def test_entra_whitespace_tenant_id_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            _wired_idp("entra", entra_tenant_id="   ")

    def test_oidc_empty_authorization_endpoint_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            _wired_idp(
                "oidc",
                sso_issuer="https://issuer.example.com",
                sso_authorization_endpoint="",
                sso_token_endpoint="https://issuer.example.com/oauth2/token",
                sso_jwks_uri="https://issuer.example.com/oauth2/keys",
            )

    def test_oidc_cross_origin_endpoints_rejected_without_an_allowlist(self) -> None:
        """The generic profile MAY widen beyond its issuer's origin, but only
        where an operator said so. Silence is same-origin, not anything."""
        with pytest.raises(ValidationError, match="authorization_endpoint failed expected-origin check"):
            _wired_idp(
                "oidc",
                sso_issuer="https://issuer.example.com",
                sso_authorization_endpoint="https://evil.example.com/oauth2/authorize",
                sso_token_endpoint="https://evil.example.com/oauth2/token",
                sso_jwks_uri="https://evil.example.com/oauth2/keys",
            )

    def test_cognito_cross_origin_endpoints_require_an_exact_allowlist(self) -> None:
        """Cognito's hosted domain is genuinely not the pool issuer's origin.

        This is why ``sso_endpoint_origins`` exists and why it is the generic
        profile's alone: the widening is per-deployment operator knowledge, so
        the same pair is refused without it and accepted with the exact origin
        named. An allowlist that could be skipped would make the break-glass
        path an unauthenticated redirect of the whole login walk.
        """
        endpoints: dict[str, Any] = {
            "sso_issuer": self._COGNITO_ISSUER,
            "sso_authorization_endpoint": f"{self._COGNITO_HOSTED_DOMAIN}/oauth2/authorize",
            "sso_token_endpoint": f"{self._COGNITO_HOSTED_DOMAIN}/oauth2/token",
            "sso_jwks_uri": f"{self._COGNITO_ISSUER}/.well-known/jwks.json",
        }

        with pytest.raises(ValidationError, match="authorization_endpoint failed expected-origin check"):
            _wired_idp("oidc", **endpoints)

        allowed = _wired_idp("oidc", sso_endpoint_origins=(self._COGNITO_HOSTED_DOMAIN,), **endpoints)
        assert allowed.sso_authorization_endpoint == f"{self._COGNITO_HOSTED_DOMAIN}/oauth2/authorize"

    def test_an_allowlist_authorizes_only_the_origin_it_names(self) -> None:
        """Naming one extra origin is not a general amnesty for cross-origin endpoints."""
        with pytest.raises(ValidationError, match="token_endpoint failed expected-origin check"):
            _wired_idp(
                "oidc",
                sso_issuer=self._COGNITO_ISSUER,
                sso_endpoint_origins=(self._COGNITO_HOSTED_DOMAIN,),
                sso_authorization_endpoint=f"{self._COGNITO_HOSTED_DOMAIN}/oauth2/authorize",
                sso_token_endpoint="https://evil.example.com/oauth2/token",
                sso_jwks_uri=f"{self._COGNITO_ISSUER}/.well-known/jwks.json",
            )

    def test_local_auth_blank_sso_field_still_rejected(self) -> None:
        """Field validator fires regardless of auth_provider — blank is always invalid.

        Local auth accepts ``sso_*`` settings (they are the wiring a deployment
        keeps while running local auth), which is exactly why a blank one must
        still be refused rather than read as "unset".
        """
        with pytest.raises(ValidationError, match="must not be blank"):
            _settings(auth_provider="local", sso_issuer="")


class TestDBURLValidation:
    """Database URL format and passphrase compatibility validation."""

    _COMPOSER_DEFAULTS: typing.ClassVar[dict[str, object]] = {
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "shareable_link_signing_key": b"\x00" * 32,
    }

    def test_landscape_url_empty_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            WebSettings(landscape_url="", **self._COMPOSER_DEFAULTS)

    def test_landscape_url_whitespace_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            WebSettings(landscape_url="   ", **self._COMPOSER_DEFAULTS)

    def test_landscape_url_malformed_rejected(self) -> None:
        with pytest.raises(ValidationError, match="invalid database URL"):
            WebSettings(landscape_url="not-a-url", **self._COMPOSER_DEFAULTS)

    def test_landscape_url_valid_sqlite_accepted(self) -> None:
        settings = WebSettings(landscape_url="sqlite:///path/audit.db", **self._COMPOSER_DEFAULTS)
        assert settings.landscape_url == "sqlite:///path/audit.db"

    def test_landscape_url_valid_postgresql_accepted(self) -> None:
        settings = WebSettings(landscape_url="postgresql://host/db", **self._COMPOSER_DEFAULTS)
        assert settings.landscape_url == "postgresql://host/db"

    def test_session_db_url_empty_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            WebSettings(session_db_url="", **self._COMPOSER_DEFAULTS)

    def test_session_db_url_whitespace_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            WebSettings(session_db_url="   ", **self._COMPOSER_DEFAULTS)

    def test_session_db_url_malformed_rejected(self) -> None:
        with pytest.raises(ValidationError, match="invalid database URL"):
            WebSettings(session_db_url="garbage", **self._COMPOSER_DEFAULTS)

    def test_session_db_url_valid_accepted(self) -> None:
        settings = WebSettings(session_db_url="sqlite:///sessions.db", **self._COMPOSER_DEFAULTS)
        assert settings.session_db_url == "sqlite:///sessions.db"

    def test_passphrase_with_postgresql_rejected(self) -> None:
        with pytest.raises(ValidationError, match="requires a SQLite"):
            WebSettings(
                landscape_url="postgresql://host/db",
                landscape_passphrase="secret",
                **self._COMPOSER_DEFAULTS,
            )

    def test_passphrase_with_sqlite_accepted(self) -> None:
        settings = WebSettings(
            landscape_url="sqlite:///audit.db",
            landscape_passphrase="secret",
            **self._COMPOSER_DEFAULTS,
        )
        assert settings.landscape_passphrase == "secret"

    def test_passphrase_without_explicit_url_accepted(self) -> None:
        """When landscape_url is None, default is SQLite — passphrase is valid."""
        settings = WebSettings(landscape_passphrase="secret", **self._COMPOSER_DEFAULTS)
        assert settings.landscape_passphrase == "secret"
        assert settings.landscape_url is None

    def test_passphrase_empty_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            WebSettings(landscape_passphrase="", **self._COMPOSER_DEFAULTS)

    def test_passphrase_whitespace_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must not be blank"):
            WebSettings(landscape_passphrase="   ", **self._COMPOSER_DEFAULTS)


def _optional_string_field_names() -> list[str]:
    """Enumerate all str | None fields on WebSettings for parametrized testing."""
    fields: list[str] = []
    for name, field_info in WebSettings.model_fields.items():
        # field_info.annotation is typed as `type[Any] | None` by pydantic,
        # but at runtime a `str | None` field is stored as a types.UnionType
        # instance.  Widen to Any so the isinstance narrowing is honest —
        # mypy otherwise treats the branch body as unreachable.
        ann: Any = field_info.annotation
        if isinstance(ann, types.UnionType):
            args = typing.get_args(ann)
            if str in args and type(None) in args:
                fields.append(name)
    return fields


class TestFieldValidatorCoverage:
    """Structural test: every str | None field must reject blank strings.

    Prevents the 'Drifting Goals' pattern — new optional string fields added
    without blank-string validators silently accumulate validation gaps.
    """

    _COMPOSER_DEFAULTS: typing.ClassVar[dict[str, object]] = {
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "shareable_link_signing_key": b"\x00" * 32,
    }

    @pytest.mark.parametrize("field_name", _optional_string_field_names())
    def test_blank_string_rejected_for_all_optional_string_fields(self, field_name: str) -> None:
        """Every str | None field must reject empty strings at config time."""
        with pytest.raises(ValidationError):
            WebSettings(**{field_name: "", **self._COMPOSER_DEFAULTS})


class TestJWKSFailureRetryFloor:
    """Regression guard for the cold-start DoS shield (elspeth-32982f17cf).

    ``jwks_failure_retry_seconds`` has a schema floor of ``ge=10``, not
    ``ge=1``.  The floor is load-bearing: during an IdP outage the FIRST
    caller pays the httpx timeout (~15s worst case) while subsequent
    callers short-circuit on the cached negative result.  A configured
    1-second retry collapses that shield — concurrent auth requests
    re-hit the dead IdP almost immediately, reinstating a partial DoS.
    Ten seconds is tight enough for fixtures to advance the window
    deliberately and loose enough that operators cannot configure the
    throttle away.  These tests fail loudly if the floor is silently
    relaxed to ``ge=1`` again.
    """

    _COMPOSER_DEFAULTS: typing.ClassVar[dict[str, object]] = {
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "shareable_link_signing_key": b"\x00" * 32,
    }

    @pytest.mark.parametrize("below_floor", [1, 2, 5, 9])
    def test_below_floor_rejected(self, below_floor: int) -> None:
        """Any value below 10 must raise ValidationError at schema time."""
        with pytest.raises(ValidationError):
            WebSettings(jwks_failure_retry_seconds=below_floor, **self._COMPOSER_DEFAULTS)

    def test_floor_value_accepted(self) -> None:
        """The boundary value ``10`` is the minimum legal configuration."""
        settings = WebSettings(jwks_failure_retry_seconds=10, **self._COMPOSER_DEFAULTS)
        assert settings.jwks_failure_retry_seconds == 10

    def test_above_floor_accepted(self) -> None:
        """Operators may raise the retry window (trading stale-serve risk for safety)."""
        settings = WebSettings(jwks_failure_retry_seconds=600, **self._COMPOSER_DEFAULTS)
        assert settings.jwks_failure_retry_seconds == 600

    def test_zero_rejected(self) -> None:
        """Zero would disable the throttle entirely — must be rejected."""
        with pytest.raises(ValidationError):
            WebSettings(jwks_failure_retry_seconds=0, **self._COMPOSER_DEFAULTS)

    def test_negative_rejected(self) -> None:
        """Negative values are schema-illegal."""
        with pytest.raises(ValidationError):
            WebSettings(jwks_failure_retry_seconds=-1, **self._COMPOSER_DEFAULTS)


class TestJWKSMaxStaleAge:
    """The operator-configured JWKS hard lifetime must be finite and positive."""

    _COMPOSER_DEFAULTS: typing.ClassVar[dict[str, object]] = {
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "shareable_link_signing_key": b"\x00" * 32,
    }

    def test_default_is_one_day(self) -> None:
        settings = WebSettings(**self._COMPOSER_DEFAULTS)
        assert settings.jwks_max_stale_seconds == 86_400

    def test_positive_override_accepted(self) -> None:
        settings = WebSettings(jwks_max_stale_seconds=1, **self._COMPOSER_DEFAULTS)
        assert settings.jwks_max_stale_seconds == 1

    @pytest.mark.parametrize("invalid", [0, -1])
    def test_non_positive_rejected(self, invalid: int) -> None:
        with pytest.raises(ValidationError):
            WebSettings(jwks_max_stale_seconds=invalid, **self._COMPOSER_DEFAULTS)


def _settings(**overrides: Any) -> WebSettings:
    """Construct WebSettings with required no-default fields + overrides.

    Mirrors the per-test construction boilerplate elsewhere in this module
    (the existing tests inline the same required-field set); collapsed here
    into a module-level helper for the advisor-config tests.
    """
    base: dict[str, Any] = {
        "composer_max_composition_turns": 20,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 20,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 30,
        "shareable_link_signing_key": b"x" * 32,
    }
    base.update(overrides)
    return WebSettings(**base)


class TestPublicBaseUrlValidation:
    """Tests for the trusted external origin used in generated email links."""

    def test_public_base_url_accepts_https_and_strips_trailing_slash(self) -> None:
        settings = _settings(public_base_url="https://composer.example.test/")

        assert settings.public_base_url == "https://composer.example.test"

    @pytest.mark.parametrize(
        "url",
        [
            "http://composer.example.test",
            "https://user:pass@composer.example.test",
            "https://127.0.0.1",
            "https://169.254.169.254",
        ],
    )
    def test_public_base_url_rejects_unsafe_origin(self, url: str) -> None:
        with pytest.raises(ValidationError):
            _settings(public_base_url=url)

    def test_public_base_url_allows_http_loopback_for_local_development(self) -> None:
        settings = _settings(public_base_url="http://127.0.0.1:8451/")

        assert settings.public_base_url == "http://127.0.0.1:8451"

    def test_email_verified_non_local_host_requires_public_base_url(self) -> None:
        with pytest.raises(ValidationError, match="public_base_url"):
            _settings(
                host="0.0.0.0",
                registration_mode="email_verified",
                secret_key="this-non-loopback-secret-is-long-enough",
                shareable_link_signing_key=b"\xab\xcd" * 16,
            )

    def test_email_verified_non_local_host_allows_configured_public_base_url(self) -> None:
        settings = _settings(
            host="0.0.0.0",
            registration_mode="email_verified",
            public_base_url="https://composer.example.test",
            secret_key="this-non-loopback-secret-is-long-enough",
            shareable_link_signing_key=b"\xab\xcd" * 16,
        )

        assert settings.public_base_url == "https://composer.example.test"


class TestComposerEndpointAffordance:
    """Phase 3 Task 2: per-role settable OpenAI-compatible endpoint."""

    def test_endpoint_settings_default_to_none(self) -> None:
        settings = _settings()

        assert settings.composer_endpoint_base_url is None
        assert settings.composer_endpoint_api_key is None
        assert settings.composer_advisor_endpoint_base_url is None
        assert settings.composer_advisor_endpoint_api_key is None

    def test_endpoint_accepts_https_url_and_key(self) -> None:
        settings = _settings(
            composer_endpoint_base_url="https://gateway.example.test/v1",
            composer_endpoint_api_key="gateway-bearer-token",
        )

        assert settings.composer_endpoint_base_url == "https://gateway.example.test/v1"
        assert settings.composer_endpoint_api_key is not None
        assert settings.composer_endpoint_api_key.get_secret_value() == "gateway-bearer-token"

    def test_advisor_endpoint_accepts_https_url_and_key(self) -> None:
        settings = _settings(
            composer_advisor_endpoint_base_url="https://advisor-gateway.example.test/v1",
            composer_advisor_endpoint_api_key="advisor-bearer-token",
        )

        assert settings.composer_advisor_endpoint_base_url == "https://advisor-gateway.example.test/v1"
        assert settings.composer_advisor_endpoint_api_key is not None
        assert settings.composer_advisor_endpoint_api_key.get_secret_value() == "advisor-bearer-token"

    def test_endpoint_allows_http_loopback_with_path(self) -> None:
        settings = _settings(
            composer_endpoint_base_url="http://127.0.0.1:8787/v1",
            composer_endpoint_api_key="loopback-bearer-token",
        )

        assert settings.composer_endpoint_base_url == "http://127.0.0.1:8787/v1"

    def test_endpoint_allows_http_ipv6_loopback(self) -> None:
        """The numeric IPv6 loopback form named in the rejection message
        (``[::1]``) must actually be accepted — locks in the claim made by
        ``test_endpoint_rejects_name_based_localhost``'s error text."""
        settings = _settings(
            composer_endpoint_base_url="http://[::1]:8787/v1",
            composer_endpoint_api_key="loopback-bearer-token",
        )

        assert settings.composer_endpoint_base_url == "http://[::1]:8787/v1"

    def test_endpoint_rejects_name_based_localhost(self) -> None:
        """``localhost`` is resolver-dependent (/etc/hosts, NSS, container
        DNS) and is not proof of on-box egress for a credential-bearing URL —
        unlike the numeric 127.0.0.1/[::1] forms, which remain accepted."""
        with pytest.raises(ValidationError, match="numeric loopback address"):
            _settings(
                composer_endpoint_base_url="http://localhost/v1",
                composer_endpoint_api_key="loopback-bearer-token",
            )

    def test_advisor_endpoint_rejects_name_based_localhost(self) -> None:
        with pytest.raises(ValidationError, match="numeric loopback address"):
            _settings(
                composer_advisor_endpoint_base_url="http://localhost/v1",
                composer_advisor_endpoint_api_key="loopback-bearer-token",
            )

    def test_endpoint_rejects_non_loopback_http(self) -> None:
        with pytest.raises(ValidationError):
            _settings(composer_endpoint_base_url="http://gateway.example.test/v1")

    def test_endpoint_rejects_query_string(self) -> None:
        with pytest.raises(ValidationError, match="query string or fragment"):
            _settings(composer_endpoint_base_url="https://gateway.example.test/v1?token=abc")

    def test_endpoint_rejects_fragment(self) -> None:
        with pytest.raises(ValidationError, match="query string or fragment"):
            _settings(composer_endpoint_base_url="https://gateway.example.test/v1#frag")

    def test_endpoint_rejects_embedded_userinfo(self) -> None:
        with pytest.raises(ValidationError, match="embedded credentials"):
            _settings(composer_endpoint_base_url="https://user:pass@gateway.example.test/v1")

    def test_advisor_endpoint_url_validation_is_independent(self) -> None:
        """The advisor endpoint field is validated the same way, separately."""
        with pytest.raises(ValidationError, match="query string or fragment"):
            _settings(composer_advisor_endpoint_base_url="https://advisor.example.test/v1?x=1")

    def test_two_model_independence_rule_is_unaffected_by_endpoints(self) -> None:
        """Per-role endpoints do not widen or narrow the exact-model-string rule.

        Known residual gap (recorded, not fixed — out of this task's scope):
        the rule compares model strings only, so it still rejects a
        same-named model pinned at two different endpoints (arguably a
        legitimate configuration), and it would not catch two differently
        named models that happen to resolve to the same weights behind one
        gateway. Endpoint-awareness was deliberately not added to this
        validator.
        """
        with pytest.raises(ValidationError, match="composer_advisor_model must differ from composer_model"):
            _settings(
                composer_model="gpt-5.5",
                composer_advisor_model="gpt-5.5",
                composer_endpoint_base_url="https://primary-gateway.example.test/v1",
                composer_advisor_endpoint_base_url="https://advisor-gateway.example.test/v1",
            )


class TestComposerEndpointCredentialPairing:
    """Fix round 1: an endpoint with no key is a credential-egress trap.

    LiteLLM does not require an explicit ``api_key`` — an unpaired
    ``*_endpoint_base_url`` would silently fall back to whatever ambient
    provider credential the process environment exposes (``OPENAI_API_KEY``
    and friends) and send it to the operator-configured endpoint. Each role
    (primary, advisor) is independently all-or-nothing.
    """

    def test_primary_base_url_without_key_rejected_naming_both_fields(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            _settings(composer_endpoint_base_url="https://gateway.example.test/v1")
        message = str(excinfo.value)
        assert "composer_endpoint_base_url" in message
        assert "composer_endpoint_api_key" in message

    def test_primary_key_without_base_url_rejected_naming_both_fields(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            _settings(composer_endpoint_api_key="orphaned-primary-key")
        message = str(excinfo.value)
        assert "composer_endpoint_base_url" in message
        assert "composer_endpoint_api_key" in message

    def test_advisor_base_url_without_key_rejected_naming_both_fields(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            _settings(composer_advisor_endpoint_base_url="https://advisor-gateway.example.test/v1")
        message = str(excinfo.value)
        assert "composer_advisor_endpoint_base_url" in message
        assert "composer_advisor_endpoint_api_key" in message

    def test_advisor_key_without_base_url_rejected_naming_both_fields(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            _settings(composer_advisor_endpoint_api_key="orphaned-advisor-key")
        message = str(excinfo.value)
        assert "composer_advisor_endpoint_base_url" in message
        assert "composer_advisor_endpoint_api_key" in message

    def test_both_unset_is_valid(self) -> None:
        settings = _settings()
        assert settings.composer_endpoint_base_url is None
        assert settings.composer_endpoint_api_key is None
        assert settings.composer_advisor_endpoint_base_url is None
        assert settings.composer_advisor_endpoint_api_key is None

    def test_both_set_is_valid_for_each_role(self) -> None:
        settings = _settings(
            composer_endpoint_base_url="https://primary-gateway.example.test/v1",
            composer_endpoint_api_key="primary-secret",
            composer_advisor_endpoint_base_url="https://advisor-gateway.example.test/v1",
            composer_advisor_endpoint_api_key="advisor-secret",
        )
        assert settings.composer_endpoint_base_url == "https://primary-gateway.example.test/v1"
        assert settings.composer_endpoint_api_key is not None
        assert settings.composer_advisor_endpoint_base_url == "https://advisor-gateway.example.test/v1"
        assert settings.composer_advisor_endpoint_api_key is not None

    def test_roles_are_independent_primary_configured_advisor_unset(self) -> None:
        """Primary fully paired + advisor fully unset is valid — the two
        roles' pairing checks do not entangle each other."""
        settings = _settings(
            composer_endpoint_base_url="https://primary-gateway.example.test/v1",
            composer_endpoint_api_key="primary-secret",
        )
        assert settings.composer_endpoint_base_url == "https://primary-gateway.example.test/v1"
        assert settings.composer_advisor_endpoint_base_url is None
        assert settings.composer_advisor_endpoint_api_key is None

    def test_roles_are_independent_advisor_configured_primary_unset(self) -> None:
        settings = _settings(
            composer_advisor_endpoint_base_url="https://advisor-gateway.example.test/v1",
            composer_advisor_endpoint_api_key="advisor-secret",
        )
        assert settings.composer_advisor_endpoint_base_url == "https://advisor-gateway.example.test/v1"
        assert settings.composer_endpoint_base_url is None
        assert settings.composer_endpoint_api_key is None


def test_advisor_must_differ_from_primary_exact() -> None:
    assert _settings().composer_allow_same_advisor_model is False
    with pytest.raises(ValidationError, match="composer_advisor_model must differ from composer_model"):
        _settings(composer_model="gpt-5.5", composer_advisor_model="gpt-5.5")


def test_advisor_distinct_normalizes_provider_prefix() -> None:
    # openrouter/openai/gpt-5.5 and gpt-5.5 denote the same model -> reject.
    with pytest.raises(ValidationError, match="must differ"):
        _settings(composer_model="openrouter/openai/gpt-5.5", composer_advisor_model="gpt-5.5")


def test_advisor_distinct_accepts_different_models() -> None:
    s = _settings(composer_model="claude-sonnet-4-6", composer_advisor_model="claude-opus-4-7")
    assert s.composer_advisor_model == "claude-opus-4-7"


@pytest.mark.parametrize("composer_model", ["gpt-5.5", "openrouter/openai/gpt-5.5"])
def test_advisor_same_model_requires_explicit_override(composer_model: str) -> None:
    with pytest.raises(ValidationError, match="must differ"):
        _settings(
            composer_model=composer_model,
            composer_advisor_model="gpt-5.5",
            composer_allow_same_advisor_model=False,
        )
    settings = _settings(
        composer_model=composer_model,
        composer_advisor_model="gpt-5.5",
        composer_allow_same_advisor_model=True,
    )
    assert settings.composer_model == composer_model
    assert settings.composer_advisor_model == "gpt-5.5"


@pytest.mark.usefixtures("required_web_env")
@pytest.mark.parametrize("override", ["true", "false", "invalid"])
def test_advisor_same_model_environment_override(monkeypatch: pytest.MonkeyPatch, override: str) -> None:
    monkeypatch.setenv("ELSPETH_WEB__COMPOSER_MODEL", "gpt-5.5")
    monkeypatch.setenv("ELSPETH_WEB__COMPOSER_ADVISOR_MODEL", "gpt-5.5")
    monkeypatch.setenv("ELSPETH_WEB__COMPOSER_ALLOW_SAME_ADVISOR_MODEL", override)
    if override == "true":
        settings = web_config.settings_from_env()
        assert settings.composer_allow_same_advisor_model is True
        assert settings.composer_model == settings.composer_advisor_model == "gpt-5.5"
    else:
        with pytest.raises(ValidationError, match="must differ" if override == "false" else "composer_allow_same_advisor_model"):
            web_config.settings_from_env()


def test_advisor_same_model_override_keeps_endpoint_credentials_required() -> None:
    with pytest.raises(ValidationError, match="composer_advisor_endpoint_base_url and composer_advisor_endpoint_api_key"):
        _settings(
            composer_model="gpt-5.5",
            composer_advisor_model="gpt-5.5",
            composer_allow_same_advisor_model=True,
            composer_advisor_endpoint_base_url="https://advisor-gateway.example.test/v1",
        )


def test_advisor_checkpoint_budget_default_and_floor() -> None:
    assert _settings().composer_advisor_checkpoint_max_passes == 2
    with pytest.raises(ValidationError):
        _settings(composer_advisor_checkpoint_max_passes=0)


def test_settings_from_env_coerces_numeric_strings_for_strict_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """ELSPETH_WEB__* values arrive as strings; strict int/float fields must
    still be settable from the environment (live regression 2026-07-22: setting
    ELSPETH_WEB__COMPOSER_PLANNER_MAX_COMPLETION_TOKENS crash-looped the
    service with int_type because settings_from_env passed the raw string to a
    strict field)."""
    import base64
    import secrets as _secrets

    from elspeth.web.config import settings_from_env

    for key, value in {
        "ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS": "30",
        "ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS": "200000",
        "ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS": "10",
        "ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS": "20.0",
        "ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE": "10",
        "ELSPETH_WEB__COMPOSER_PLANNER_MAX_COMPLETION_TOKENS": "32768",
        "ELSPETH_WEB__COMPOSER_PLANNER_MAX_PROVIDER_CALLS": "80",
        "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY": base64.b64encode(_secrets.token_bytes(32)).decode(),
        "ELSPETH_WEB__OPERATOR_METRICS_BEARER_TOKEN": "operator-metrics-token-from-environment-0001",
    }.items():
        monkeypatch.setenv(key, value)

    settings = settings_from_env()

    assert settings.composer_planner_max_completion_tokens == 32768
    assert settings.composer_planner_max_provider_calls == 80
    assert settings.composer_max_composition_turns == 30
    assert settings.composer_timeout_seconds == 20.0
    assert settings.operator_metrics_bearer_token is not None
    assert settings.operator_metrics_bearer_token.get_secret_value() == "operator-metrics-token-from-environment-0001"


_REQUIRED_ENV_FOR_RATE_LIMIT_TESTS = {
    "ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS": "30",
    "ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS": "200000",
    "ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS": "10",
    "ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS": "20.0",
    "ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE": "10",
}


@pytest.mark.usefixtures("required_web_env")
def test_settings_from_env_reads_execution_rate_limit_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator's run rate-limit block must be settable from the environment.

    A composition cannot carry ``rate_limit``, so this is the only place a web
    deployment can raise the engine's 200 calls/minute default. ``WebSettings``
    is loaded by a hand-rolled env reader: a nested-model field that is not
    registered as a JSON object reaches pydantic as a raw string and crash-loops
    the service at startup.
    """
    from elspeth.web.config import settings_from_env

    for key, value in _REQUIRED_ENV_FOR_RATE_LIMIT_TESTS.items():
        monkeypatch.setenv(key, value)

    assert settings_from_env().execution_rate_limit.get_service_config("openrouter").requests_per_minute == 200

    monkeypatch.setenv(
        "ELSPETH_WEB__EXECUTION_RATE_LIMIT",
        '{"default_limiter_wait_seconds":2.5,"services":{"openrouter":{"requests_per_minute":60000,"limiter_wait_seconds":1.5}}}',
    )
    configured = settings_from_env().execution_rate_limit

    assert configured.get_service_config("openrouter").requests_per_minute == 60000
    assert configured.get_service_config("openrouter").limiter_wait_seconds == 1.5
    assert configured.get_service_config("bedrock").requests_per_minute == 200
    assert configured.get_service_config("bedrock").limiter_wait_seconds == 2.5


@pytest.mark.usefixtures("required_web_env")
@pytest.mark.parametrize(
    ("raw", "error"),
    [
        pytest.param("not json", RuntimeError, id="not-json"),
        pytest.param("[1, 2]", RuntimeError, id="array-not-object"),
        pytest.param('{"default_requests_per_minute": 0}', ValidationError, id="zero-rate"),
        pytest.param('{"default_limiter_wait_seconds": 0}', ValidationError, id="zero-wait-cap"),
        pytest.param('{"services":{"api":{"limiter_wait_seconds": -1}}}', ValidationError, id="negative-service-wait-cap"),
        pytest.param('{"persistence_path":"counter.db"}', ValidationError, id="web-counter-path"),
        pytest.param('{"enabled":false,"persistence_path":"counter.db"}', ValidationError, id="disabled-web-counter-path"),
        pytest.param('{"bogus": 1}', ValidationError, id="unknown-key"),
    ],
)
def test_settings_from_env_rejects_malformed_execution_rate_limit(
    monkeypatch: pytest.MonkeyPatch, raw: str, error: type[Exception]
) -> None:
    from elspeth.web.config import settings_from_env

    for key, value in _REQUIRED_ENV_FOR_RATE_LIMIT_TESTS.items():
        monkeypatch.setenv(key, value)
    assert settings_from_env().execution_rate_limit.default_requests_per_minute == 200

    monkeypatch.setenv("ELSPETH_WEB__EXECUTION_RATE_LIMIT", raw)
    with pytest.raises(error):
        settings_from_env()


def test_settings_from_env_derives_deployment_region_only_from_ambient_aws_region(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    from elspeth.web.config import settings_from_env

    for key, value in {
        "ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS": "30",
        "ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS": "200000",
        "ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS": "10",
        "ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS": "20.0",
        "ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE": "10",
        "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY": base64.b64encode(b"deployment-region-signing-key-01").decode(),
        "AWS_REGION": "ap-southeast-1",
    }.items():
        monkeypatch.setenv(key, value)

    settings = settings_from_env()

    assert settings.deployment_aws_region == "ap-southeast-1"


@pytest.mark.usefixtures("required_web_env")
def test_settings_from_env_parses_s3_source_profiles_without_repr_leaking_private_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_bucket = "operator-private-bucket-marker"
    private_prefix = "operator-private-prefix-marker"
    monkeypatch.setenv("AWS_REGION", "ap-southeast-1")
    monkeypatch.setenv(
        "ELSPETH_WEB__AWS_S3_SOURCE_PROFILES",
        json.dumps(
            [
                {
                    "alias": "demo-input",
                    "bucket": private_bucket,
                    "prefix": private_prefix,
                }
            ]
        ),
    )

    settings = web_config.settings_from_env()

    assert settings.deployment_aws_region == "ap-southeast-1"
    assert settings.aws_s3_source_profiles[0].alias == "demo-input"
    assert settings.aws_s3_source_profiles[0].bucket == private_bucket
    assert settings.aws_s3_source_profiles[0].prefix == private_prefix
    assert private_bucket not in repr(settings.aws_s3_source_profiles[0])
    assert private_prefix not in repr(settings.aws_s3_source_profiles[0])


@pytest.mark.usefixtures("required_web_env")
def test_settings_from_env_parses_textract_profiles_without_repr_leaking_private_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_bucket = "operator-private-bucket-marker"
    private_prefix = "operator-private-prefix-marker"
    monkeypatch.setenv("AWS_REGION", "ap-southeast-1")
    monkeypatch.setenv(
        "ELSPETH_WEB__AWS_TEXTRACT_PROFILES",
        json.dumps(
            [
                {
                    "alias": "acceptance-docs",
                    "bucket": private_bucket,
                    "key_prefix": private_prefix,
                }
            ]
        ),
    )

    settings = web_config.settings_from_env()

    assert settings.aws_textract_profiles[0].alias == "acceptance-docs"
    assert settings.aws_textract_profiles[0].bucket == private_bucket
    assert settings.aws_textract_profiles[0].key_prefix == private_prefix
    assert private_bucket not in repr(settings.aws_textract_profiles[0])
    assert private_prefix not in repr(settings.aws_textract_profiles[0])


def test_settings_from_env_rejects_invalid_textract_profiles_without_echoing_private_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_bucket = "operator-private-bucket-marker"
    monkeypatch.setenv(
        "ELSPETH_WEB__AWS_TEXTRACT_PROFILES",
        json.dumps(
            [
                {"alias": "acceptance-docs", "bucket": private_bucket},
                {"alias": "acceptance-docs", "bucket": "other-private-bucket-marker"},
            ]
        ),
    )

    with pytest.raises(RuntimeError) as exc_info:
        web_config.settings_from_env()

    assert "AWS_TEXTRACT_PROFILES" in str(exc_info.value).upper()
    assert private_bucket not in str(exc_info.value)


@pytest.mark.usefixtures("required_web_env")
def test_settings_from_env_parses_azure_search_profiles_without_repr_leaking_private_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_endpoint = "https://operator-private-marker.search.windows.net"
    monkeypatch.setenv(
        "ELSPETH_WEB__AZURE_SEARCH_PROFILES",
        json.dumps(
            [
                {
                    "alias": "policies",
                    "endpoint": private_endpoint,
                    "auth": "managed_identity",
                    "indexes": ["approved-documents"],
                }
            ]
        ),
    )

    settings = web_config.settings_from_env()

    assert settings.azure_search_profiles[0].alias == "policies"
    assert settings.azure_search_profiles[0].endpoint == private_endpoint
    assert settings.azure_search_profiles[0].indexes == ("approved-documents",)
    assert "operator-private-marker" not in repr(settings.azure_search_profiles[0])


@pytest.mark.parametrize(
    "profiles",
    [
        pytest.param(
            [
                {
                    "alias": "policies",
                    "endpoint": "https://operator-private-marker.search.windows.net",
                    "auth": "managed_identity",
                    "indexes": "any",
                },
                {
                    "alias": "policies",
                    "endpoint": "https://operator-private-marker.search.windows.net",
                    "auth": "managed_identity",
                    "indexes": "any",
                },
            ],
            id="duplicate-alias",
        ),
        pytest.param(
            [{"alias": "policies", "endpoint": "https://operator-private-marker.search.windows.net", "auth": "managed_identity"}],
            id="index-pin-absent",
        ),
    ],
)
def test_settings_from_env_rejects_invalid_azure_search_profiles_without_echoing_private_binding(
    monkeypatch: pytest.MonkeyPatch,
    profiles: list[dict[str, object]],
) -> None:
    monkeypatch.setenv("ELSPETH_WEB__AZURE_SEARCH_PROFILES", json.dumps(profiles))

    with pytest.raises(RuntimeError) as exc_info:
        web_config.settings_from_env()

    assert "AZURE_SEARCH_PROFILES" in str(exc_info.value).upper()
    assert "operator-private-marker" not in str(exc_info.value)


def test_settings_from_env_rejects_duplicate_s3_profile_aliases_without_echoing_private_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_bucket = "operator-private-bucket-marker"
    monkeypatch.setenv(
        "ELSPETH_WEB__AWS_S3_SOURCE_PROFILES",
        json.dumps(
            [
                {"alias": "demo-input", "bucket": private_bucket},
                {"alias": "demo-input", "bucket": "other-private-bucket-marker"},
            ]
        ),
    )

    with pytest.raises(RuntimeError) as exc_info:
        web_config.settings_from_env()

    assert "AWS_S3_SOURCE_PROFILES" in str(exc_info.value).upper()
    assert private_bucket not in str(exc_info.value)


def test_settings_from_env_rejects_reserved_web_deployment_region_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_WEB__DEPLOYMENT_AWS_REGION", "us-east-1")

    with pytest.raises(RuntimeError, match="reserved"):
        web_config.settings_from_env()


@pytest.mark.parametrize(
    ("aws_region", "aws_default_region"),
    [
        ("ap-southeast-1", "us-east-1"),
        (" ", None),
        (None, "moon_east_1"),
    ],
)
def test_settings_from_env_rejects_conflicting_blank_or_unsupported_ambient_region(
    monkeypatch: pytest.MonkeyPatch,
    aws_region: str | None,
    aws_default_region: str | None,
) -> None:
    if aws_region is not None:
        monkeypatch.setenv("AWS_REGION", aws_region)
    if aws_default_region is not None:
        monkeypatch.setenv("AWS_DEFAULT_REGION", aws_default_region)

    with pytest.raises(RuntimeError, match=r"AWS.*REGION"):
        web_config.settings_from_env()


@pytest.mark.usefixtures("required_web_env")
def test_settings_from_env_retains_well_formed_unsupported_region_for_scoped_unavailability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "moon-east-1")

    settings = web_config.settings_from_env()

    assert settings.deployment_aws_region == "moon-east-1"


def test_direct_web_settings_construction_may_inject_deployment_region() -> None:
    assert _settings(deployment_aws_region="eu-west-1").deployment_aws_region == "eu-west-1"


class TestDevAdminUser:
    """dev_admin_user gates the short-term dev user-management surface."""

    def test_defaults_to_disabled(self) -> None:
        assert _settings().dev_admin_user is None

    def test_accepts_a_local_auth_username(self) -> None:
        assert _settings(dev_admin_user="john").dev_admin_user == "john"

    def test_rejected_for_oidc_provider(self) -> None:
        with pytest.raises(ValidationError, match="dev_admin_user requires auth_provider=local"):
            _wired_idp("oidc", sso_issuer="https://issuer.example.com", dev_admin_user="john")

    def test_rejected_for_entra_provider(self) -> None:
        with pytest.raises(ValidationError, match="dev_admin_user requires auth_provider=local"):
            _wired_idp("entra", entra_tenant_id="tenant", dev_admin_user="john")

    def test_rejected_when_blank(self) -> None:
        with pytest.raises(ValidationError, match="dev_admin_user"):
            _settings(dev_admin_user="   ")

    @pytest.mark.usefixtures("required_web_env")
    def test_settable_from_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ELSPETH_WEB__DEV_ADMIN_USER", "john")
        assert web_config.settings_from_env().dev_admin_user == "john"


# ==========================================================================
# Break-glass SSO endpoint overrides.
#
# The four sso_* endpoint settings let an operator bypass discovery when an
# IdP's document is wrong or unreachable. Until this landed they were accepted
# unvalidated beyond a blank check, which made the break-glass path the
# weakest way into a deployment: a typo — or an environment variable set by
# something other than the operator — could point the token endpoint anywhere.
# ==========================================================================

_VANGUARD_ISSUER = "https://idp.example.gov.au"


def _vanguard(**overrides: Any) -> WebSettings:
    return _wired_idp("vanguard", sso_issuer=_VANGUARD_ISSUER, **overrides)


def _all_four(origin: str = _VANGUARD_ISSUER, **overrides: Any) -> dict[str, Any]:
    values = {
        "sso_authorization_endpoint": f"{origin}/authorize",
        "sso_token_endpoint": f"{origin}/token",
        "sso_jwks_uri": f"{origin}/keys",
        "sso_userinfo_endpoint": f"{origin}/userinfo",
    }
    values.update(overrides)
    return values


def test_no_endpoint_overrides_is_the_ordinary_case() -> None:
    """Positive control: discovery is the default and must stay unencumbered."""
    settings = _vanguard()
    assert settings.sso_authorization_endpoint is None


def test_all_four_overrides_on_an_expected_origin_are_accepted() -> None:
    """The other positive control — a break-glass path that refused everything
    would pass every test below and be useless in the outage it exists for."""
    settings = _vanguard(**_all_four())
    assert settings.sso_token_endpoint == f"{_VANGUARD_ISSUER}/token"


# entra and google put sso_issuer in their DERIVED forbidden set, so it is
# always None on those profiles. A narrowing assert on it here refused a
# correct break-glass configuration with a bare "Assertion failed" naming no
# setting — and only when Python ran without -O, which made the recovery path
# behave differently in production than under test. These two cases are
# parametrized over the profiles that forbid the setting, because the ones
# that require it could never have shown the defect.
_ISSUERLESS_PROFILES = [
    ("entra", {"entra_tenant_id": "11111111-2222-3333-4444-555555555555"}, "https://login.microsoftonline.com"),
    ("google", {"google_hosted_domain": "example.gov.au"}, "https://accounts.google.com"),
]


@pytest.mark.parametrize(("provider", "profile_setting", "origin"), _ISSUERLESS_PROFILES)
def test_break_glass_is_reachable_on_a_profile_that_forbids_an_issuer_setting(
    provider: str, profile_setting: dict[str, Any], origin: str
) -> None:
    """The outage this path exists for does not skip the IdPs whose issuer is
    derived. Both origins here are the profile's OWN expected origin, so the
    policy below would have accepted them all along."""
    settings = _wired_idp(provider, **profile_setting, **_all_four(origin))

    assert settings.sso_token_endpoint == f"{origin}/token"


@pytest.mark.parametrize(("provider", "profile_setting", "origin"), _ISSUERLESS_PROFILES)
def test_an_off_origin_override_is_still_refused_on_those_profiles(provider: str, profile_setting: dict[str, Any], origin: str) -> None:
    """The other half of the pair, and the reason the one above is not enough:
    a 'fix' that merely deleted the origin check would satisfy it. Reaching
    the policy is the point — being reachable is not the same as being open."""
    values = _all_four(origin, sso_token_endpoint="https://attacker.example.net/token")
    with pytest.raises(ValidationError, match="token_endpoint failed expected-origin check"):
        _wired_idp(provider, **profile_setting, **values)


@pytest.mark.parametrize("omitted", ["sso_authorization_endpoint", "sso_token_endpoint", "sso_jwks_uri"])
def test_a_partial_override_is_refused(omitted: str) -> None:
    """All-or-none. A partial override silently mixes operator-supplied and
    discovered endpoints, so WHICH origin policy applied to WHICH URL would
    depend on which variables happened to be set."""
    values = _all_four()
    values[omitted] = None
    with pytest.raises(ValidationError, match="all-or-none"):
        _vanguard(**values)


def test_userinfo_alone_is_not_an_override() -> None:
    """With no endpoints to pair it with there is nothing to bypass discovery
    FOR, so a lone userinfo is a misconfiguration rather than a narrow override."""
    with pytest.raises(ValidationError, match="sso_userinfo_endpoint requires"):
        _vanguard(sso_userinfo_endpoint=f"{_VANGUARD_ISSUER}/userinfo")


def test_omitting_only_userinfo_is_allowed() -> None:
    """userinfo is the one genuinely optional endpoint; a provider that does
    not publish one is not misconfigured."""
    settings = _vanguard(**_all_four(sso_userinfo_endpoint=None))
    assert settings.sso_userinfo_endpoint is None


@pytest.mark.parametrize("field", ["sso_authorization_endpoint", "sso_token_endpoint", "sso_jwks_uri", "sso_userinfo_endpoint"])
def test_an_override_may_not_leave_the_profiles_expected_origins(field: str) -> None:
    """THE point of validating these at all.

    An override names a DIFFERENT URL on an origin the IdP is expected to
    serve from. It is not a way to leave that set — otherwise break-glass is
    an unauthenticated redirect of the whole login walk, and jwks_uri is the
    worst of the four because it supplies the keys every signature is checked
    against.
    """
    with pytest.raises(ValidationError, match=f"{field.removeprefix('sso_')} failed expected-origin check"):
        _vanguard(**_all_four(**{field: "https://attacker.example.net/path"}))


def test_an_override_still_meets_every_ssrf_check() -> None:
    """The overrides go through the same parse as a discovered endpoint —
    being operator-supplied does not exempt them."""
    with pytest.raises(ValidationError, match="failed HTTPS check"):
        _vanguard(**_all_four(sso_token_endpoint="http://idp.example.gov.au/token"))


class TestInstanceId:
    """``instance_id`` (6b-3, elspeth-31878c9787): the process identity on the wire and in the fence rows.

    The value is placed verbatim on every response header, so it is held to a
    header-safe shape; ``None`` (the production setting) mints a fresh id at
    startup so two replicas never share one.
    """

    def test_defaults_to_none_so_each_process_mints_its_own(self) -> None:
        assert _settings().instance_id is None

    @pytest.mark.parametrize("value", ["web-7f3a2c1e-9b4d-4f6a-8c2e-1d5b7a9c3e0f", "rA--replica.1_x", "a", "A" * 128])
    def test_accepts_header_safe_ids(self, value: str) -> None:
        assert _settings(instance_id=value).instance_id == value

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("", id="blank"),
            pytest.param("   ", id="whitespace"),
            pytest.param(" web", id="leading-space"),
            pytest.param("-web", id="leading-dash"),
            pytest.param("web\r\nX-Injected: 1", id="crlf"),
            pytest.param("has space", id="space"),
            pytest.param("wéb", id="non-ascii"),
            pytest.param("A" * 129, id="too-long"),
        ],
    )
    def test_rejects_unsafe_ids(self, value: str) -> None:
        with pytest.raises(ValidationError, match="instance_id"):
            _settings(instance_id=value)

    @pytest.mark.usefixtures("required_web_env")
    def test_settable_from_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ELSPETH_WEB__INSTANCE_ID", "rA--pinned.01")
        assert web_config.settings_from_env().instance_id == "rA--pinned.01"

    def test_blank_environment_value_is_refused_not_treated_as_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ELSPETH_WEB__INSTANCE_ID", "")
        with pytest.raises(ValidationError, match="instance_id"):
            web_config.settings_from_env()


class TestWorkflowGovernanceSwitch:
    def test_defaults_to_off(self) -> None:
        assert _settings().workflow_governance == "off"

    def test_accepts_on(self) -> None:
        assert _settings(workflow_governance="on").workflow_governance == "on"

    @pytest.mark.parametrize("value", ["true", "1", "ON", "yes", "", "enforce"])
    def test_rejects_other_spellings(self, value: str) -> None:
        with pytest.raises(ValidationError, match="Input should be 'off' or 'on'"):
            _settings(workflow_governance=value)

    @pytest.mark.usefixtures("required_web_env")
    def test_settable_from_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ELSPETH_WEB__WORKFLOW_GOVERNANCE", "on")
        assert web_config.settings_from_env().workflow_governance == "on"

    def test_open_local_governance_is_constructible_for_readiness(self) -> None:
        settings = _settings(auth_provider="local", registration_mode="open", workflow_governance="on")
        assert (settings.registration_mode, settings.workflow_governance) == ("open", "on")

    def test_governance_without_compartment_is_constructible_for_readiness(self) -> None:
        settings = _settings(registration_mode="closed", workflow_governance="on")
        assert settings.compartment_id is None


class TestCompartmentId:
    @pytest.mark.parametrize("value", ["a", "0", "alpha", "compartment-a", "a" * 63])
    def test_accepts_bounded_lowercase_shape(self, value: str) -> None:
        assert _settings(compartment_id=value).compartment_id == value

    @pytest.mark.parametrize("value", ["Alpha", "-alpha", "alpha_beta", "alpha beta", "alpha\n", "a" * 64])
    def test_rejects_bad_shape(self, value: str) -> None:
        with pytest.raises(ValidationError, match="compartment_id must match"):
            _settings(compartment_id=value)


class TestQuotaDefaultsWhenEnabled:
    """Quotas on means a first personal cap can always be written.

    A policy row stores tokens AND storage; an administrator sets one at a
    time and the other comes from the deployment default. A half-configured
    deployment therefore refuses every first cap for a reason nobody can fix
    from the panel, so it must not start.
    """

    def test_no_quota_setting_at_all_is_quotas_off(self) -> None:
        assert _settings().quotas_enabled is False

    def test_both_defaults_is_quotas_on(self) -> None:
        settings = _settings(quota_default_tokens_per_day=1000, quota_default_storage_bytes=2000)
        assert settings.quotas_enabled is True

    @pytest.mark.parametrize(
        "partial",
        [
            {"quota_default_tokens_per_day": 1000},
            {"quota_default_storage_bytes": 2000},
            {"quota_container_tokens_per_day": 1000},
            {"quota_container_storage_bytes": 2000},
            {"quota_container_tokens_per_day": 1000, "quota_default_tokens_per_day": 10},
        ],
    )
    def test_any_quota_setting_without_both_defaults_refuses_to_start(self, partial: dict[str, int]) -> None:
        with pytest.raises(ValidationError, match="both quota_default_tokens_per_day and quota_default_storage_bytes must be set"):
            _settings(**partial)

    def test_a_container_ceiling_is_accepted_beside_both_defaults(self) -> None:
        settings = _settings(quota_default_tokens_per_day=10, quota_default_storage_bytes=20, quota_container_tokens_per_day=1000)
        assert settings.quotas_enabled is True


class TestComposerContextBudgetSettings:
    """Required token cap, shed marks and the lowered planner request-byte default."""

    _BASE: typing.ClassVar[dict[str, object]] = {
        "composer_max_composition_turns": 20,
        "composer_max_discovery_turns": 20,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 30,
        "shareable_link_signing_key": b"x" * 32,
    }

    def test_token_cap_is_required_and_named_in_the_error(self) -> None:
        with pytest.raises(ValidationError, match="composer_context_max_prompt_tokens") as refused:
            WebSettings(**self._BASE)
        # The byte maximum is derived from it, so its absence is not reported as a second error.
        assert {error["loc"] for error in refused.value.errors()} == {("composer_context_max_prompt_tokens",)}

    @pytest.mark.parametrize("bad", [0, -1, 1.5, "200000"])
    def test_token_cap_must_be_a_positive_strict_int(self, bad: object) -> None:
        with pytest.raises(ValidationError, match="composer_context_max_prompt_tokens"):
            WebSettings(**self._BASE, composer_context_max_prompt_tokens=bad)

    def test_defaults(self) -> None:
        settings = WebSettings(**self._BASE, composer_context_max_prompt_tokens=200_000)

        assert settings.composer_context_max_prompt_tokens == 200_000
        assert settings.composer_context_shed_above == 0.85
        assert settings.composer_context_shed_to == 0.60
        # Derived: 8 bytes per token of the cap. Pin history: a fixed 983040 (960 KiB) until 0.8.18.
        assert settings.composer_planner_max_request_bytes == 1_600_000

    def test_the_byte_maximum_multiplier_is_the_budgets_sparsest_plausible_density(self) -> None:
        from elspeth.web.composer.context_budget import CONTEXT_BUDGET_MAX_MEASURED_BYTES_PER_TOKEN

        assert web_config.COMPOSER_REQUEST_BYTES_PER_PROMPT_TOKEN == CONTEXT_BUDGET_MAX_MEASURED_BYTES_PER_TOKEN

    def test_an_integer_subtype_cap_the_field_accepts_also_derives_the_byte_maximum(self) -> None:
        # The strict int field accepts any int subclass but bool (an IntEnum
        # member, for one) and stores a plain int, so the derivation must
        # accept the same values rather than leave the placeholder in place.
        import enum

        class TokenCap(enum.IntEnum):
            WINDOW = 200_000

        class Tokens(int):
            pass

        for cap in (TokenCap.WINDOW, Tokens(200_000)):
            settings = WebSettings(**self._BASE, composer_context_max_prompt_tokens=cap)
            assert type(settings.composer_context_max_prompt_tokens) is int
            assert type(settings.composer_planner_max_request_bytes) is int
            assert settings.composer_planner_max_request_bytes == 1_600_000

    @pytest.mark.parametrize("explicit", [1, 983040, 5_000_000])
    def test_an_explicit_byte_maximum_is_kept(self, explicit: int) -> None:
        settings = WebSettings(**self._BASE, composer_context_max_prompt_tokens=200_000, composer_planner_max_request_bytes=explicit)
        assert settings.composer_planner_max_request_bytes == explicit

    @pytest.mark.parametrize("bad", [0, 1.5, "200000", True])
    def test_a_bad_token_cap_is_refused_on_its_own_field(self, bad: object) -> None:
        with pytest.raises(ValidationError, match="composer_context_max_prompt_tokens") as refused:
            WebSettings(**self._BASE, composer_context_max_prompt_tokens=bad)
        assert {error["loc"] for error in refused.value.errors()} == {("composer_context_max_prompt_tokens",)}

    @pytest.mark.usefixtures("required_web_env")
    @pytest.mark.parametrize(("explicit", "expected"), [(None, 123456 * 8), ("2000000", 2_000_000)])
    def test_env_loader_derives_or_keeps_the_byte_maximum(
        self, monkeypatch: pytest.MonkeyPatch, explicit: str | None, expected: int
    ) -> None:
        monkeypatch.setenv("ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS", "123456")
        if explicit is None:
            monkeypatch.delenv("ELSPETH_WEB__COMPOSER_PLANNER_MAX_REQUEST_BYTES", raising=False)
        else:
            monkeypatch.setenv("ELSPETH_WEB__COMPOSER_PLANNER_MAX_REQUEST_BYTES", explicit)

        assert web_config.settings_from_env().composer_planner_max_request_bytes == expected

    @pytest.mark.parametrize(
        ("above", "to"),
        [(0.6, 0.6), (0.5, 0.6), (0.9, 0.95)],
    )
    def test_shed_to_must_be_below_shed_above(self, above: float, to: float) -> None:
        with pytest.raises(ValidationError, match="composer_context_shed_to must be below composer_context_shed_above"):
            WebSettings(
                **self._BASE,
                composer_context_max_prompt_tokens=200_000,
                composer_context_shed_above=above,
                composer_context_shed_to=to,
            )

    @pytest.mark.parametrize(
        "overrides",
        [
            {"composer_context_shed_above": 0.0},
            {"composer_context_shed_above": 1.01},
            {"composer_context_shed_to": 0.0},
            {"composer_context_shed_to": 1.0},
        ],
    )
    def test_shed_marks_are_bounded(self, overrides: dict[str, float]) -> None:
        with pytest.raises(ValidationError):
            WebSettings(**self._BASE, composer_context_max_prompt_tokens=200_000, **overrides)

    @pytest.mark.usefixtures("required_web_env")
    def test_env_loader_accepts_the_three_new_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS", "123456")
        monkeypatch.setenv("ELSPETH_WEB__COMPOSER_CONTEXT_SHED_ABOVE", "0.9")
        monkeypatch.setenv("ELSPETH_WEB__COMPOSER_CONTEXT_SHED_TO", "0.5")

        settings = web_config.settings_from_env()

        assert settings.composer_context_max_prompt_tokens == 123456
        assert settings.composer_context_shed_above == 0.9
        assert settings.composer_context_shed_to == 0.5

    @pytest.mark.usefixtures("required_web_env")
    def test_env_loader_without_the_token_cap_fails_naming_the_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS", raising=False)

        with pytest.raises((ValidationError, RuntimeError), match="composer_context_max_prompt_tokens"):
            web_config.settings_from_env()
