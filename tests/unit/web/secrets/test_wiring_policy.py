"""SecretWiringPolicy — the fail-closed secret→destination authorization authority.

Adjudicated policy (elspeth-f3c1aafd25): deny all secret wiring by default;
allow only when a server-authored destination allowlist authorizes the EXACT
(secret, component_type, plugin, option_key) tuple. LLM text/tool args are
never approval. Server-scoped or high-sensitivity refs are deny-by-default
unless explicitly allowlisted — which the exact-name rule gives structurally:
no rule, no wiring, whatever the scope.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from elspeth.web.secrets.wiring_policy import (
    EMPTY_SECRET_WIRING_POLICY,
    SecretWiringPolicy,
    SecretWiringRule,
    SecretWiringRuleSettings,
    secret_wiring_authorization_error,
)

_RULE = SecretWiringRule(
    secret="OPENROUTER_API_KEY",
    component_type="transform",
    plugin="azure_content_safety",
    option_key="api_key",
)


def _policy(*rules: SecretWiringRule) -> SecretWiringPolicy:
    return SecretWiringPolicy(rules=rules)


class TestSecretWiringPolicyAuthority:
    def test_exact_match_authorizes(self) -> None:
        error = secret_wiring_authorization_error(
            _policy(_RULE),
            secret_name="OPENROUTER_API_KEY",
            component_type="transform",
            plugin="azure_content_safety",
            option_key="api_key",
        )
        assert error is None

    @pytest.mark.parametrize(
        ("secret_name", "component_type", "plugin", "option_key"),
        [
            # Each axis off by one — every near-miss denies.
            ("OPENAI_API_KEY", "transform", "azure_content_safety", "api_key"),
            ("OPENROUTER_API_KEY", "sink", "azure_content_safety", "api_key"),
            ("OPENROUTER_API_KEY", "transform", "azure_prompt_shield", "api_key"),
            ("OPENROUTER_API_KEY", "transform", "azure_content_safety", "token"),
        ],
    )
    def test_near_miss_on_any_axis_denies(
        self,
        secret_name: str,
        component_type: str,
        plugin: str,
        option_key: str,
    ) -> None:
        error = secret_wiring_authorization_error(
            _policy(_RULE),
            secret_name=secret_name,
            component_type=component_type,
            plugin=plugin,
            option_key=option_key,
        )
        assert error is not None
        assert secret_name in error

    def test_empty_policy_denies_everything(self) -> None:
        error = secret_wiring_authorization_error(
            EMPTY_SECRET_WIRING_POLICY,
            secret_name="OPENROUTER_API_KEY",
            component_type="transform",
            plugin="azure_content_safety",
            option_key="api_key",
        )
        assert error is not None

    def test_none_policy_denies_everything(self) -> None:
        """An absent policy is the deny-by-default posture, not an allow."""
        error = secret_wiring_authorization_error(
            None,
            secret_name="OPENROUTER_API_KEY",
            component_type="transform",
            plugin="azure_content_safety",
            option_key="api_key",
        )
        assert error is not None

    def test_denial_message_names_the_wiring_and_the_policy_seam(self) -> None:
        error = secret_wiring_authorization_error(
            EMPTY_SECRET_WIRING_POLICY,
            secret_name="OPENROUTER_API_KEY",
            component_type="sink",
            plugin="database",
            option_key="url",
        )
        assert error is not None
        assert "OPENROUTER_API_KEY" in error
        assert "database" in error
        assert "url" in error
        assert "secret_wiring_allowlist" in error

    def test_nested_option_path_requires_exact_rule(self) -> None:
        """Dotted field paths (nested markers via patch paths) match exactly."""
        nested_rule = SecretWiringRule(
            secret="DB_PASSWORD",
            component_type="sink",
            plugin="database",
            option_key="provider_config.password",
        )
        assert (
            secret_wiring_authorization_error(
                _policy(nested_rule),
                secret_name="DB_PASSWORD",
                component_type="sink",
                plugin="database",
                option_key="provider_config.password",
            )
            is None
        )
        # The bare tail key is NOT the dotted path — deny.
        assert (
            secret_wiring_authorization_error(
                _policy(nested_rule),
                secret_name="DB_PASSWORD",
                component_type="sink",
                plugin="database",
                option_key="password",
            )
            is not None
        )

    def test_rules_are_frozen(self) -> None:
        with pytest.raises((AttributeError, TypeError)):
            _RULE.secret = "OTHER"  # type: ignore[misc]


_REQUIRED_WEB_ENV = {
    "ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS": "15",
    "ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS": "200000",
    "ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS": "10",
    "ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS": "85.0",
    "ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE": "10",
    "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY": "0" * 64,
}


class TestSecretWiringRuleOnEmittedOption:
    """Settings load refuses a rule whose destination is inside an option written to output."""

    @pytest.mark.parametrize(
        ("component_type", "plugin", "option_key", "option_name"),
        [
            ("source", "csv", "field_mapping.api_key", "field_mapping"),
            ("source", "csv", "field_mapping", "field_mapping"),
            ("sink", "csv", "headers.api_key", "headers"),
            ("transform", "field_mapper", "mapping.api_key", "mapping"),
            ("transform", "blob_fetch", "content_type_field", "content_type_field"),
            ("transform", "blob_fetch", "content_type_field.api_key", "content_type_field"),
        ],
    )
    def test_rule_inside_an_emitted_option_is_refused(self, component_type: str, plugin: str, option_key: str, option_name: str) -> None:
        with pytest.raises(ValidationError) as exc_info:
            SecretWiringRuleSettings(secret="WIRED_KEY", component_type=component_type, plugin=plugin, option_key=option_key)

        message = str(exc_info.value)
        assert f"secret 'WIRED_KEY', {component_type} plugin '{plugin}', option_key '{option_key}'" in message
        assert f"is inside option '{option_name}', whose value is written to output" in message

    @pytest.mark.parametrize(
        ("component_type", "plugin", "option_key"),
        [
            ("source", "csv", "api_key"),
            # The same option name on a plugin kind that does not emit it.
            ("sink", "csv", "field_mapping.api_key"),
            # A key that merely starts with an emitted option's name.
            ("sink", "csv", "headers_token"),
            ("source", "azure_blob", "sas_token"),
            ("transform", "blob_fetch", "allowed_content_types.api_key"),
        ],
    )
    def test_control_rules_off_emitted_options_still_load(self, component_type: str, plugin: str, option_key: str) -> None:
        rule = SecretWiringRuleSettings(secret="WIRED_KEY", component_type=component_type, plugin=plugin, option_key=option_key)
        assert rule.option_key == option_key

    def test_existing_rule_on_an_emitted_option_stops_settings_load_naming_the_rule(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Upgrade behaviour: a deployment already holding such a rule does not load its settings.

        The whole settings load fails, as for any other invalid wiring rule, and
        the error names the offending rule by position and by its secret,
        component, plugin and option_key. No rule is silently dropped.
        """
        from elspeth.web.config import settings_from_env

        for name, value in _REQUIRED_WEB_ENV.items():
            monkeypatch.setenv(name, value)
        rules = [
            {"secret": "WIRED_KEY", "component_type": "source", "plugin": "csv", "option_key": "api_key"},
            {"secret": "WIRED_KEY", "component_type": "sink", "plugin": "csv", "option_key": "headers.api_key"},
        ]
        monkeypatch.setenv("ELSPETH_WEB__SECRET_WIRING_ALLOWLIST", json.dumps(rules))

        with pytest.raises(ValidationError) as exc_info:
            settings_from_env()

        errors = exc_info.value.errors(include_input=False)
        assert [error["loc"] for error in errors] == [("secret_wiring_allowlist", 1)]
        assert errors[0]["msg"] == (
            "Value error, secret_wiring_allowlist rule (secret 'WIRED_KEY', sink plugin 'csv', option_key "
            "'headers.api_key') is inside option 'headers', whose value is written to output (a sink writes "
            "these names as the artifact's header row, so the value reaches the output bytes). A secret cannot "
            "be wired there; remove this rule."
        )

    def test_control_existing_rules_off_emitted_options_load_from_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.web.config import settings_from_env

        for name, value in _REQUIRED_WEB_ENV.items():
            monkeypatch.setenv(name, value)
        rules = [{"secret": "WIRED_KEY", "component_type": "source", "plugin": "csv", "option_key": "api_key"}]
        monkeypatch.setenv("ELSPETH_WEB__SECRET_WIRING_ALLOWLIST", json.dumps(rules))

        settings = settings_from_env()

        assert [(r.secret, r.component_type, r.plugin, r.option_key) for r in settings.secret_wiring_allowlist] == [
            ("WIRED_KEY", "source", "csv", "api_key")
        ]

    @pytest.mark.parametrize("option_key", ["content_type_field", "content_type_field.api_key"])
    def test_output_naming_rule_stops_settings_load(self, monkeypatch: pytest.MonkeyPatch, option_key: str) -> None:
        from elspeth.web.config import settings_from_env

        for name, value in _REQUIRED_WEB_ENV.items():
            monkeypatch.setenv(name, value)
        rule = {"secret": "WIRED_KEY", "component_type": "transform", "plugin": "blob_fetch", "option_key": option_key}
        monkeypatch.setenv("ELSPETH_WEB__SECRET_WIRING_ALLOWLIST", json.dumps([rule]))

        with pytest.raises(ValidationError) as exc_info:
            settings_from_env()

        errors = exc_info.value.errors(include_input=False)
        assert [error["loc"] for error in errors] == [("secret_wiring_allowlist", 0)]
        assert f"secret 'WIRED_KEY', transform plugin 'blob_fetch', option_key '{option_key}'" in errors[0]["msg"]
        assert "is inside option 'content_type_field', whose value is written to output" in errors[0]["msg"]

    def test_non_output_option_rule_loads_from_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.web.config import settings_from_env

        for name, value in _REQUIRED_WEB_ENV.items():
            monkeypatch.setenv(name, value)
        rule = {"secret": "WIRED_KEY", "component_type": "transform", "plugin": "blob_fetch", "option_key": "url"}
        monkeypatch.setenv("ELSPETH_WEB__SECRET_WIRING_ALLOWLIST", json.dumps([rule]))

        settings = settings_from_env()

        assert [(r.secret, r.component_type, r.plugin, r.option_key) for r in settings.secret_wiring_allowlist] == [
            ("WIRED_KEY", "transform", "blob_fetch", "url")
        ]
