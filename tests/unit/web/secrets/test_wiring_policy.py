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

from elspeth.plugins.infrastructure.azure_auth import AzureAuthConfig
from elspeth.plugins.infrastructure.power_automate import normalize_allowed_origin
from elspeth.web.secrets.wiring_policy import (
    EMPTY_SECRET_WIRING_POLICY,
    SecretWiringPolicy,
    SecretWiringRule,
    SecretWiringRuleSettings,
    _normalize_secret_wiring_origin,
    runtime_secret_wiring_policy,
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

    def test_blob_rule_origin_is_normalized_and_changes_the_policy_hash(self) -> None:
        first = SecretWiringRuleSettings(
            secret="BLOB_KEY",
            component_type="source",
            plugin="azure_blob",
            option_key="sas_token",
            origin="HTTPS://TeamStore.Blob.Core.Windows.Net.:443",
        )
        second = first.model_copy(update={"origin": "https://other.blob.core.windows.net"})

        assert first.origin == "https://teamstore.blob.core.windows.net"
        assert runtime_secret_wiring_policy((first,)).canonical_hash != runtime_secret_wiring_policy((second,)).canonical_hash

    def test_blob_origin_uses_the_shared_normalization_once(self) -> None:
        address = "https://storage.example.."
        assert _normalize_secret_wiring_origin(address) == normalize_allowed_origin(address, permit_nondefault_port=True)

    def test_blob_rule_preserves_an_explicit_nondefault_https_port(self) -> None:
        rule = SecretWiringRuleSettings(
            secret="BLOB_KEY",
            component_type="source",
            plugin="azure_blob",
            option_key="sas_token",
            origin="HTTPS://Blob.Private.Internal.:8443",
        )

        assert rule.origin == "https://blob.private.internal:8443"

    @pytest.mark.parametrize(
        ("rule_origin", "address"),
        [
            ("https://teamstore.blob.core.windows.net/", "https://teamstore.blob.core.windows.net"),
            ("https://teamstore.blob.core.windows.net", "https://teamstore.blob.core.windows.net/"),
        ],
    )
    def test_blob_origin_treats_one_trailing_slash_as_the_origin(self, rule_origin: str, address: str) -> None:
        settings = SecretWiringRuleSettings(
            secret="BLOB_KEY", component_type="source", plugin="azure_blob", option_key="sas_token", origin=rule_origin
        )

        assert (
            secret_wiring_authorization_error(
                runtime_secret_wiring_policy((settings,)),
                secret_name="BLOB_KEY",
                component_type="source",
                plugin="azure_blob",
                option_key="sas_token",
                component_options={"account_url": address},
            )
            is None
        )

    @pytest.mark.parametrize("component_type", ["source", "sink"])
    def test_blob_managed_identity_rule_has_no_secret_and_binds_origin(self, component_type: str) -> None:
        rule = SecretWiringRuleSettings(
            component_type=component_type,
            plugin="azure_blob",
            option_key="use_managed_identity",
            origin="https://teamstore.blob.core.windows.net",
        )

        runtime = runtime_secret_wiring_policy((rule,))
        assert runtime.rules[0].secret is None
        assert runtime.rules[0].origin == "https://teamstore.blob.core.windows.net"

    def test_rules_with_and_without_a_secret_name_share_one_policy_hash(self) -> None:
        identity = SecretWiringRule(None, "source", "azure_blob", "use_managed_identity", "https://a.example")
        named = SecretWiringRule("OPENROUTER_API_KEY", "transform", "llm", "api_key")

        both = SecretWiringPolicy(rules=(identity, named)).canonical_hash

        assert both == SecretWiringPolicy(rules=(named, identity)).canonical_hash
        assert both not in {SecretWiringPolicy(rules=(rule,)).canonical_hash for rule in (identity, named)}

    @pytest.mark.parametrize(("option", "secret"), [("use_managed_identity", None), ("sas_token", "SAS"), ("client_secret", "CLIENT")])
    def test_blob_address_is_judged_without_surrounding_space_as_the_client_uses_it(self, option: str, secret: str | None) -> None:
        policy = _policy(SecretWiringRule(secret, "sink", "azure_blob", option, "https://a.example"))

        def denial(address: str, rules: SecretWiringPolicy = policy) -> str | None:
            return secret_wiring_authorization_error(
                rules,
                secret_name=secret,
                component_type="sink",
                plugin="azure_blob",
                option_key=option,
                component_options={"account_url": address},
            )

        assert AzureAuthConfig(use_managed_identity=True, account_url=" https://a.example\n").account_url == "https://a.example"
        assert denial(" https://a.example\n") is None
        assert denial(" https://b.example\n") is not None
        for rules in (policy, EMPTY_SECRET_WIRING_POLICY):
            error = denial("https://a.example/container", rules)
            assert error and "'account_url' must be a bare HTTPS address such as https://name.blob.core.windows.net" in error

    def test_blob_managed_identity_rule_refuses_a_secret_name(self) -> None:
        with pytest.raises(ValidationError, match="must omit secret"):
            SecretWiringRuleSettings(
                secret="BLOB_KEY",
                component_type="source",
                plugin="azure_blob",
                option_key="use_managed_identity",
                origin="https://teamstore.blob.core.windows.net",
            )

    def test_secret_destination_rule_still_requires_a_secret_name(self) -> None:
        with pytest.raises(ValidationError, match="requires secret"):
            SecretWiringRuleSettings(component_type="source", plugin="azure_blob", option_key="sas_token", origin="https://store.example")

    @pytest.mark.parametrize(
        "origin",
        [
            "http://store.example",
            "https://user@store.example",
            "https://*.example",
            "https://store.example//",
            "https://store.example/path",
            "https://store.example?region=one",
            "https://store.example#part",
        ],
    )
    def test_blob_rule_refuses_non_origin_addresses(self, origin: str) -> None:
        with pytest.raises(ValidationError):
            SecretWiringRuleSettings(
                secret="BLOB_KEY", component_type="sink", plugin="azure_blob", option_key="client_secret", origin=origin
            )

    def test_origin_is_refused_for_a_destination_without_an_authored_address(self) -> None:
        with pytest.raises(ValidationError, match="does not use an author-chosen address"):
            SecretWiringRuleSettings(
                secret="BLOB_CONNECTION",
                component_type="source",
                plugin="azure_blob",
                option_key="connection_string",
                origin="https://teamstore.blob.core.windows.net",
            )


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
        ("component_type", "plugin", "option_key", "origin"),
        [
            ("source", "csv", "api_key", None),
            # The same option name on a plugin kind that does not emit it.
            ("sink", "csv", "field_mapping.api_key", None),
            # A key that merely starts with an emitted option's name.
            ("sink", "csv", "headers_token", None),
            ("source", "azure_blob", "sas_token", "https://teamstore.blob.core.windows.net"),
            ("transform", "blob_fetch", "allowed_content_types.api_key", None),
        ],
    )
    def test_control_rules_off_emitted_options_still_load(
        self, component_type: str, plugin: str, option_key: str, origin: str | None
    ) -> None:
        rule = SecretWiringRuleSettings(
            secret="WIRED_KEY", component_type=component_type, plugin=plugin, option_key=option_key, origin=origin
        )
        assert rule.option_key == option_key

    def test_blob_rule_without_origin_stops_settings_load_and_names_the_rule(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.web.config import settings_from_env
        from elspeth.web.doctor import sanitize_error

        for name, value in _REQUIRED_WEB_ENV.items():
            monkeypatch.setenv(name, value)
        rule = {"secret": "BLOB_KEY", "component_type": "source", "plugin": "azure_blob", "option_key": "sas_token"}
        monkeypatch.setenv("ELSPETH_WEB__SECRET_WIRING_ALLOWLIST", json.dumps([rule, rule]))

        with pytest.raises(ValidationError) as exc_info:
            settings_from_env()

        message = exc_info.value.errors(include_input=False)[0]["msg"]
        assert "secret_wiring_allowlist" in message
        assert "secret 'BLOB_KEY', source plugin 'azure_blob', option_key 'sas_token'" in message
        assert "add origin" in message
        assert (
            sanitize_error("settings", exc_info.value) == "settings (ValidationError: secret_wiring_allowlist.0, secret_wiring_allowlist.1)"
        )

    def test_existing_rule_on_an_emitted_option_stops_settings_load_naming_the_rule(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Invalid wiring stops settings load and identifies the rule; no rule is silently dropped."""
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
