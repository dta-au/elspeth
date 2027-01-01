"""Contract tests for the bounded control-plane credential detector."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
from urllib.parse import urlparse

import pytest

from elspeth.contracts.credential_material import (
    CREDENTIAL_DETECTOR_VERSION,
    CREDENTIAL_PATTERNS,
    REDACTED_CREDENTIAL_TEXT,
    CredentialMaterialFinding,
    CredentialTraversalPolicy,
    find_credential_material,
    is_secret_field,
    scrub_credential_material,
)

_NO_DECLARED_PATHS = CredentialTraversalPolicy(declared_credential_paths=())


def _openai_key(marker: str = "sk-proj-", fill: str = "a") -> str:
    return marker + fill * 20 + "T3Bl" + "bkFJ" + fill.upper() * 20


def _repeat(value: str, length: int) -> str:
    return (value * (length // len(value) + 1))[:length]


def _shared_sk_examples() -> dict[str, str]:
    alphanumeric = "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0z"
    hex_alphabet = "0123456789abcdef"
    return {
        "openai": _openai_key("sk-"),
        "sk_32_hex": "sk-" + _repeat(hex_alphabet, 32),
        "sk_32_lower_alphanumeric": "sk-" + _repeat("abc1def2ghi3", 32),
        "sk_48_alphanumeric": "sk-" + _repeat(alphanumeric, 48),
    }


def _token_examples() -> dict[str, str]:
    web_token = "eyJ" + "a" * 14 + "." + "eyJ" + "b" * 14 + "." + "c" * 20
    slack_groups = "123-456-ABCDEF"
    digits_a = _repeat("1234567890", 12)
    digits_b = _repeat("2345678901", 13)
    digits_c = _repeat("3456789012", 12)
    alphanumeric = "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0z"
    hex_alphabet = "0123456789abcdef"
    slack_app_body = "-".join(("1", "AbCd", "2345", "aabbgz"))
    return {
        "openai_project_key": _openai_key(),
        "openai_service_account_key": _openai_key("sk-svcacct-"),
        "openai_service_key": _openai_key("sk-service-"),
        "openai_admin_key": _openai_key("sk-admin-"),
        "api_key": _shared_sk_examples()["openai"],
        "langfuse_secret_key": "sk-lf-" + "-".join(_repeat(hex_alphabet, length) for length in (8, 4, 4, 4, 12)),
        "anthropic_api_key": "sk-ant-api03-" + "a" * 93 + "AA",
        "anthropic_admin_key": "sk-ant-admin01-" + "b" * 93 + "AA",
        "anthropic_token": "sk-ant-" + "oat01-" + "c" * 93 + "AA",
        "openrouter_key": "sk-or-v1-" + _repeat(alphanumeric, 64),
        "github_server_token": "ghs_" + "12345" + "_" + web_token,
        "github_fine_grained_pat": "github_pat_" + "e" * 82,
        **{f"github_{prefix}_token": prefix + "_" + "f" * 36 for prefix in ("ghp", "gho", "ghu", "ghs", "ghr")},
        "google_api_key": "AIza" + "g" * 35,
        **{f"aws_{prefix.lower()}_access_key": prefix + "A0" * 8 for prefix in ("AKIA", "ASIA", "ABIA", "ACCA")},
        "slack_extended_app_token": "xoxe.xapp-" + slack_app_body,
        "slack_app_token": "xapp-" + slack_app_body,
        "slack_workflow_token": "xwfp-" + slack_groups,
        "slack_bot_token": "xoxb-" + digits_a + "-" + digits_b + "-" + _repeat(alphanumeric, 24),
        "slack_user_token": "xoxp-" + "-".join((digits_a, digits_b, digits_c, _repeat(alphanumeric, 32))),
        "slack_workspace_token": "xoxa-2-" + "-".join((digits_a, digits_b, digits_c, _repeat(hex_alphabet, 32))),
        "slack_refresh_token": "xoxr-" + digits_a + "-" + digits_b + "-" + _repeat(alphanumeric, 24),
        "slack_xoxe_token": "xoxe-1-" + _repeat(alphanumeric, 146),
        "oauth_web_token": web_token,
        "azure_storage_key": "a" * 76 + "+ASt" + "b" * 5 + "A" + "==",
        "azure_function_key": "a" * 20 + "-" + "a" * 23 + "AzFu" + "b" * 5 + "Q" + "==",
        "azure_cosmos_key": "a" * 76 + "ACDb" + "b" * 5 + "g" + "==",
        "azure_batch_key": "a" * 76 + "+ABa" + "b" * 5 + "w" + "==",
        "azure_service_bus_key": "a" * 33 + "+ASb" + "A" + "b" * 5 + "=",
        "azure_event_hubs_key": "a" * 33 + "+AEh" + "P" + "b" * 5 + "=",
        "azure_search_key": "a" * 42 + "AzSe" + "A" + "b" * 5,
        "azure_container_registry_key": "a" * 42 + "+ACR" + "z" * 6,
        "azure_ad_client_secret": "aB7" + "0Q~" + _repeat("cD9_", 34),
        "authorization_bearer": "Authorization:" + " Bearer " + _repeat(alphanumeric, 40),
    }


def _token_negative_examples() -> dict[str, tuple[str, ...]]:
    examples = _token_examples()
    blocked_left_boundary = {name: ("x" + candidate,) for name, candidate in examples.items()}
    blocked_left_boundary.update(
        {
            "api_key": (
                "sk-learn-based-classification-pipeline",
                "de" + "sk-" + _repeat("0123456789abcdef", 32),
                _shared_sk_examples()["sk_32_lower_alphanumeric"] + "a",
                _shared_sk_examples()["sk_48_alphanumeric"] + "a",
            ),
            "slack_extended_app_token": ("xoxe.xapp-token-format",),
            "slack_workspace_token": ("xoxa-placeholder-value",),
            "authorization_bearer": ("Bearer " + _repeat("ordinary-description", 24),),
        }
    )
    return blocked_left_boundary


def _historical_real_form_examples() -> tuple[tuple[str, str], ...]:
    examples = _token_examples()
    alphanumeric = "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0z"
    two_group_bot = "xoxb-" + _repeat("1234567890", 12) + "-" + _repeat(alphanumeric, 24)
    rotated_bot = "xoxe.xoxb-1-" + _repeat(alphanumeric, 166)
    rotated_user = "xoxe.xoxp-1-" + _repeat(alphanumeric, 166)
    historical_acr = _repeat("aB3+", 42) + "+ACR" + "A" + _repeat("bC4/", 5)
    sas_url = "https://example.test/path?" + "sig=" + _repeat(alphanumeric, 24)
    return (
        ("5c:openai_project_key", examples["openai_project_key"]),
        ("5c:openai_service_account_key", examples["openai_service_account_key"]),
        ("5c:openai_service_key", examples["openai_service_key"]),
        ("5c:openai_admin_key", examples["openai_admin_key"]),
        ("5c:openai_key", _shared_sk_examples()["openai"]),
        ("5c:anthropic_api_key", examples["anthropic_api_key"]),
        ("5c:anthropic_admin_key", examples["anthropic_admin_key"]),
        ("5c:anthropic_token", examples["anthropic_token"]),
        ("5c:openrouter_key", examples["openrouter_key"]),
        ("5c:github_server_token", examples["github_server_token"]),
        ("5c:github_fine_grained_pat", examples["github_fine_grained_pat"]),
        ("5c:github_ghp_token", examples["github_ghp_token"]),
        ("5c:github_gho_token", examples["github_gho_token"]),
        ("5c:github_ghu_token", examples["github_ghu_token"]),
        ("5c:github_ghs_token", examples["github_ghs_token"]),
        ("5c:github_ghr_token", examples["github_ghr_token"]),
        ("5c:google_api_key", examples["google_api_key"]),
        ("5c:aws_akia_access_key", examples["aws_akia_access_key"]),
        ("5c:aws_asia_access_key", examples["aws_asia_access_key"]),
        ("5c:aws_abia_access_key", examples["aws_abia_access_key"]),
        ("5c:aws_acca_access_key", examples["aws_acca_access_key"]),
        ("5c:slack_extended_app_token", examples["slack_extended_app_token"]),
        ("5c:slack_app_token", examples["slack_app_token"]),
        ("5c:slack_workflow_token", examples["slack_workflow_token"]),
        ("5c:slack_xoxb_token", two_group_bot),
        ("5c:slack_xoxp_token", examples["slack_user_token"]),
        ("5c:slack_xoxa_token", examples["slack_workspace_token"]),
        ("5c:slack_xoxr_token", examples["slack_refresh_token"]),
        ("5c:slack_xoxe_token", examples["slack_xoxe_token"]),
        ("5c:slack_rotated_bot_token", rotated_bot),
        ("5c:slack_rotated_user_token", rotated_user),
        ("5c:oauth_web_token", examples["oauth_web_token"]),
        ("5c:azure_storage_key", examples["azure_storage_key"]),
        ("5c:azure_function_key", examples["azure_function_key"]),
        ("5c:azure_cosmos_key", examples["azure_cosmos_key"]),
        ("5c:azure_batch_key", examples["azure_batch_key"]),
        ("5c:azure_service_bus_key", examples["azure_service_bus_key"]),
        ("5c:azure_event_hubs_key", examples["azure_event_hubs_key"]),
        ("5c:azure_search_key", examples["azure_search_key"]),
        ("5c:azure_container_registry_key", historical_acr),
        ("5c:azure_ad_client_secret", examples["azure_ad_client_secret"]),
        ("5c:authorization_bearer", examples["authorization_bearer"]),
        ("2f:aws_access_key", examples["aws_akia_access_key"]),
        ("2f:bearer_token", examples["authorization_bearer"]),
        ("2f:anthropic_key", examples["anthropic_token"]),
        ("2f:openrouter_key", examples["openrouter_key"]),
        ("2f:openai_key", _shared_sk_examples()["sk_48_alphanumeric"]),
        ("2f:github_fine_grained_pat", examples["github_fine_grained_pat"]),
        ("2f:github_token", examples["github_ghp_token"]),
        ("2f:google_api_key", examples["google_api_key"]),
        ("2f:slack_token", examples["slack_user_token"]),
        ("2f:slack_app_token", examples["slack_app_token"]),
        ("2f:slack_workspace_token", examples["slack_xoxe_token"]),
        ("2f:jwt", examples["oauth_web_token"]),
        ("2f:azure_storage_key", examples["azure_storage_key"]),
        ("2f:sas_signature", sas_url),
    )


@pytest.mark.parametrize(
    ("value", "category"),
    [
        (_token_examples()["aws_akia_access_key"], "token_shape"),
        (_token_examples()["anthropic_api_key"], "token_shape"),
        (_token_examples()["openrouter_key"], "token_shape"),
        (_token_examples()["openai_project_key"], "token_shape"),
        (_token_examples()["github_fine_grained_pat"], "token_shape"),
        ("-----BEGIN PRIVATE KEY-----", "private_key"),  # secret-scan: allow-this-line
        ("https://user:pass@example.test/path", "credential_url"),
        ("https://example.test/path?api%5Fkey=value", "sensitive_url_parameter"),
        ("mongodb://user:pass@example.test/db", "credential_url"),  # secret-scan: allow-this-line
    ],
)
def test_recognized_string_forms_return_value_free_categories(value: str, category: str) -> None:
    finding = find_credential_material({"ordinary": [{"nested": value}]}, _NO_DECLARED_PATHS)

    assert finding is not None
    assert finding.category == category
    assert value not in repr(finding)


def test_every_registered_token_pattern_has_positive_and_negative_controls() -> None:
    examples = _token_examples()
    negative_examples = _token_negative_examples()
    registered = {credential_pattern.name for credential_pattern in CREDENTIAL_PATTERNS}

    assert set(examples) == registered
    assert set(negative_examples) == registered
    for credential_pattern in CREDENTIAL_PATTERNS:
        assert credential_pattern.pattern.search(examples[credential_pattern.name]) is not None, credential_pattern.name
        assert find_credential_material(examples[credential_pattern.name], _NO_DECLARED_PATHS) is not None, credential_pattern.name
        for ordinary in negative_examples[credential_pattern.name]:
            assert credential_pattern.pattern.search(ordinary) is None, credential_pattern.name
            assert find_credential_material(ordinary, _NO_DECLARED_PATHS) is None, credential_pattern.name


def test_shared_sk_row_recognizes_each_maker_form() -> None:
    for form, candidate in _shared_sk_examples().items():
        finding = find_credential_material(candidate, _NO_DECLARED_PATHS)

        assert finding is not None, form
        assert finding.pattern_name == "api_key", form


def test_real_maker_forms_from_both_historical_tables_remain_recognized() -> None:
    historical = _historical_real_form_examples()

    assert len(historical) == 56
    assert len({label for label, _candidate in historical}) == 56
    for label, candidate in historical:
        assert find_credential_material(candidate, _NO_DECLARED_PATHS) is not None, label


@pytest.mark.parametrize("candidate", _token_examples().values())
@pytest.mark.parametrize(
    "context",
    [
        "alone",
        "sentence",
        "single_quotes",
        "double_quotes",
        "json",
        "url_query",
        "equals",
        "colon",
        "open_parenthesis",
        "before_period",
        "before_comma",
        "before_semicolon",
        "before_close_parenthesis",
        "written_newline",
    ],
)
def test_each_maker_is_found_at_an_allowed_left_boundary(candidate: str, context: str) -> None:
    value = {
        "alone": candidate,
        "sentence": f"Use {candidate} for this synthetic test.",
        "single_quotes": f"'{candidate}'",
        "double_quotes": f'"{candidate}"',
        "json": json.dumps({"value": candidate}),
        "url_query": f"https://example.test/path?value={candidate}",
        "equals": f"value={candidate}",
        "colon": f"value:{candidate}",
        "open_parenthesis": f"value({candidate}",
        "before_period": candidate + ".",
        "before_comma": candidate + ",",
        "before_semicolon": candidate + ";",
        "before_close_parenthesis": candidate + ")",
        "written_newline": r"\n" + candidate,
    }[context]

    assert find_credential_material(value, _NO_DECLARED_PATHS) is not None


def test_marker_text_without_the_maker_shape_is_ordinary() -> None:
    checksum = base64.b64encode(hashlib.sha512(b"ordinary row value").digest()).decode()
    harmless = (
        "desk-arrangement-for-the-new-office",
        "task-list-for-the-whole-department",
        "sk-learn-based-classification-pipeline",
        checksum,
        f"integrity-sha512-{checksum}",
        "Bearer authentication-requirements-overview",
        "sig=ConfigurationOverviewForUsers",
        *(f"The documentation names {credential_pattern.marker} without a token." for credential_pattern in CREDENTIAL_PATTERNS),
    )

    for value in harmless:
        assert find_credential_material(value, _NO_DECLARED_PATHS) is None, value


def test_sk_22_urlsafe_text_is_not_distinguishable_from_ordinary_language() -> None:
    candidate = "sk-" + _repeat("classification-pipeline", 22)

    assert find_credential_material(candidate, _NO_DECLARED_PATHS) is None


def test_bearer_without_an_authorization_header_does_not_make_a_key() -> None:
    candidate = "Bearer " + _repeat("ordinary-description", 24)

    assert find_credential_material(candidate, _NO_DECLARED_PATHS) is None


def test_azure_ad_client_secret_shape_does_not_match_ordinary_text() -> None:
    ordinary = "The design has 7Q~ as a notation, but it does not put that marker at the maker's fixed position inside a client secret."

    assert find_credential_material(ordinary, _NO_DECLARED_PATHS) is None


@pytest.mark.parametrize("written_blank", (r"\n", r"\r", r"\t"))
def test_written_blank_is_an_allowed_left_boundary_without_decoding(written_blank: str) -> None:
    candidate = _token_examples()["github_ghp_token"]

    assert find_credential_material(written_blank + candidate, _NO_DECLARED_PATHS) is not None
    assert find_credential_material("n" + candidate, _NO_DECLARED_PATHS) is None


@pytest.mark.parametrize(
    "candidate",
    [
        _token_examples()["github_ghp_token"],
        _token_examples()["openai_project_key"],
        _token_examples()["slack_workspace_token"],
    ],
)
@pytest.mark.parametrize("suffix", ("_", "-prod"))
def test_open_length_formats_do_not_need_a_right_boundary(candidate: str, suffix: str) -> None:
    assert find_credential_material(candidate + suffix, _NO_DECLARED_PATHS) is not None


@pytest.mark.parametrize("suffix", ("_", "-", ".", ","))
def test_fixed_length_formats_accept_non_alphanumeric_suffixes(suffix: str) -> None:
    assert find_credential_material(_token_examples()["aws_akia_access_key"] + suffix, _NO_DECLARED_PATHS) is not None


@pytest.mark.parametrize("suffix", ("a", "7"))
def test_fixed_length_formats_reject_an_alphanumeric_suffix(suffix: str) -> None:
    assert find_credential_material(_token_examples()["aws_akia_access_key"] + suffix, _NO_DECLARED_PATHS) is None


@pytest.mark.parametrize(
    "candidate",
    [
        _shared_sk_examples()["sk_32_hex"],
        _shared_sk_examples()["sk_32_lower_alphanumeric"],
        _shared_sk_examples()["sk_48_alphanumeric"],
    ],
)
@pytest.mark.parametrize("suffix", ("-backup", "_old"))
def test_ambiguous_fixed_sk_forms_reject_token_suffixes(candidate: str, suffix: str) -> None:
    assert find_credential_material(candidate + suffix, _NO_DECLARED_PATHS) is None


@pytest.mark.parametrize("candidate", _shared_sk_examples().values())
def test_shared_sk_forms_accept_an_equals_delimiter(candidate: str) -> None:
    assert find_credential_material(candidate + "=value", _NO_DECLARED_PATHS) is not None


@pytest.mark.parametrize("suffix", ("-backup", "_old", "=value"))
def test_unmistakable_or_historical_fixed_forms_accept_non_alphanumeric_suffixes(suffix: str) -> None:
    for pattern_name, candidate in _token_examples().items():
        assert find_credential_material(candidate + suffix, _NO_DECLARED_PATHS) is not None, pattern_name


def test_base64_without_an_azure_marker_is_ordinary_except_in_a_declared_secret_field() -> None:
    value = "a" * 86 + "=="

    assert find_credential_material(value, _NO_DECLARED_PATHS) is None
    policy = CredentialTraversalPolicy(declared_credential_paths=(("secret_key",),))
    finding = find_credential_material({"secret_key": value}, policy)
    assert finding is not None
    assert finding.category == "credential_field"
    assert finding.field_name == "secret_key"


@pytest.mark.parametrize("key", ["api_key", "API-KEY", "nested_token", "connection_string"])
@pytest.mark.parametrize("value", ["literal", 1, False, ["literal"], {"nested": "literal"}])
def test_non_empty_values_under_credential_fields_are_refused(key: str, value: object) -> None:
    policy = CredentialTraversalPolicy(declared_credential_paths=(("options", key),))
    finding = find_credential_material({"options": {key: value}}, policy)

    assert finding is not None
    assert finding.category == "credential_field"


def test_exact_managed_references_are_allowed_but_literal_fallback_is_not() -> None:
    policy = CredentialTraversalPolicy(declared_credential_paths=(("api_key",),), env_ref_names={"SERVICE_TOKEN"})

    assert find_credential_material({"api_key": {"secret_ref": "SERVICE_TOKEN"}}, policy) is None
    assert find_credential_material({"api_key": {"secret_ref": "SERVICE_TOKEN", "secret_scope": "user"}}, policy) is None
    assert find_credential_material({"api_key": "${SERVICE_TOKEN}"}, policy) is None
    fallback = "${SERVICE_TOKEN:-sk-" + "a" * 24 + "}"
    finding = find_credential_material({"api_key": fallback}, policy)
    assert finding is not None
    assert finding.category == "credential_field"


def test_managed_reference_contents_are_bounded_and_scanned() -> None:
    token = "ghp_" + "a" * 36

    policy = CredentialTraversalPolicy(declared_credential_paths=(("api_key",),))
    token_finding = find_credential_material({"api_key": {"secret_ref": token}}, policy)
    bounded = CredentialTraversalPolicy(declared_credential_paths=(("api_key",),), max_string_bytes=16)
    oversized_finding = find_credential_material({"api_key": {"secret_ref": "a" * 500}}, bounded)

    assert token_finding is not None
    assert token_finding.category == "token_shape"
    assert token not in repr(token_finding)
    assert oversized_finding is not None
    assert oversized_finding.category == "traversal_limit"


@pytest.mark.parametrize("key", ["access_token", "accessToken", "access-token", "custom-token"])
def test_undeclared_credential_named_fields_are_ordinary_audit_values(key: str) -> None:
    value = {key: "low-entropy-secret"}

    finding = find_credential_material(value, _NO_DECLARED_PATHS)

    assert finding is None
    assert scrub_credential_material(value) == value


@pytest.mark.parametrize(
    "value",
    [
        {"secret_ref": ""},
        {"secret_ref": "SERVICE_TOKEN", "extra": "value"},
        {"secret_ref": "SERVICE_TOKEN", "secret_scope": "unknown"},
        "${UNDECLARED_TOKEN}",
        "prefix-${SERVICE_TOKEN}",
        base64.b64encode(b"credential bytes").decode(),
    ],
)
def test_inexact_or_unapproved_values_under_credential_fields_are_refused(value: object) -> None:
    policy = CredentialTraversalPolicy(declared_credential_paths=(("api_key",),), env_ref_names={"SERVICE_TOKEN"})
    finding = find_credential_material({"api_key": value}, policy)

    assert finding is not None
    assert finding.category == "credential_field"


def test_structural_key_exemptions_remain_ordinary_values() -> None:
    assert (
        find_credential_material(
            {
                "data_key": "results",
                "data-key": "results",
                "dataKey": "results",
                "alternate_key": "customer_code",
                "alternate-key": "customer_code",
                "alternateKey": "customer_code",
            },
            _NO_DECLARED_PATHS,
        )
        is None
    )


def test_mapping_keys_are_scanned_without_returning_the_key() -> None:
    secret_key = _openai_key("sk-")
    finding = find_credential_material({secret_key: "ordinary"}, _NO_DECLARED_PATHS)

    assert finding is not None
    assert finding.location == "mapping_key"
    assert secret_key not in repr(finding)


def test_single_url_decode_does_not_become_recursive_decode() -> None:
    once_encoded = "https://example.test/path?api%5Fkey=value"
    twice_encoded = "https://example.test/path?api%255Fkey=value"

    assert find_credential_material(once_encoded, _NO_DECLARED_PATHS) is not None
    assert find_credential_material(twice_encoded, _NO_DECLARED_PATHS) is None


def test_once_decoded_url_values_are_scanned_for_token_shapes() -> None:
    candidate = _openai_key()
    once_encoded = candidate.replace("-", "%2D")

    finding = find_credential_material(f"https://example.test/path?ordinary={once_encoded}", _NO_DECLARED_PATHS)

    assert finding is not None
    assert finding.category == "sensitive_url_parameter"


def test_a_rejected_http_url_without_a_credential_keeps_the_surrounding_text() -> None:
    malformed = "provider detail before http://[ordinary update after"

    assert find_credential_material(malformed, _NO_DECLARED_PATHS) is None
    assert scrub_credential_material(malformed) == malformed


def test_a_rejected_http_url_with_userinfo_still_hides_the_whole_text() -> None:
    malformed = "provider detail before http://app:synthetic-pass@[db/x after"

    assert find_credential_material(malformed, _NO_DECLARED_PATHS) is not None
    assert scrub_credential_material(malformed) == REDACTED_CREDENTIAL_TEXT


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("see http://[ and " + _openai_key(), id="key-after-unparseable-url"),
        pytest.param(_openai_key() + " then http://[", id="key-before-unparseable-url"),
        pytest.param({"first": "http://[", "second": _openai_key()}, id="key-in-a-later-value"),
        pytest.param(["http://[", {"nested": _token_examples()["aws_akia_access_key"]}], id="key-in-a-later-item"),
    ],
)
def test_an_unparseable_url_does_not_stop_the_scan(value: object) -> None:
    finding = find_credential_material(value, _NO_DECLARED_PATHS)

    assert finding is not None
    assert finding.category == "token_shape"


@pytest.mark.parametrize(
    ("value", "category"),
    [
        pytest.param("http://app:Hunter2xyz@[db/x", "credential_url", id="userinfo-with-password"),
        pytest.param("see http://app@[db/x", "credential_url", id="userinfo-user-only"),
        pytest.param("http://[db/x?api_key=abc", "sensitive_url_parameter", id="query-parameter-name"),
        pytest.param("http://[db/x#access_token=abc", "sensitive_url_parameter", id="fragment-parameter-name"),
    ],
)
def test_url_text_the_parser_rejects_still_gets_the_userinfo_and_parameter_checks(value: str, category: str) -> None:
    with pytest.raises(ValueError):
        urlparse(value.removeprefix("see "))

    finding = find_credential_material(value, _NO_DECLARED_PATHS)

    assert finding is not None
    assert finding.category == category


@pytest.mark.parametrize("value", ["ref://[section: 2", "http://[db/x and port: 5432"])
def test_text_the_url_parser_rejects_without_credentials_is_admitted(value: str) -> None:
    with pytest.raises(ValueError):
        urlparse(value)

    assert find_credential_material(value, _NO_DECLARED_PATHS) is None


def test_an_over_long_secret_reference_is_a_literal_in_a_credential_field() -> None:
    policy = CredentialTraversalPolicy(declared_credential_paths=(("api_key",),))
    finding = find_credential_material({"api_key": {"secret_ref": "a" * 300}}, policy)

    assert finding is not None
    assert finding.category == "credential_field"


def test_json_escapes_are_scanned_after_the_owner_decodes_them() -> None:
    candidate = _openai_key()
    decoded = json.loads(json.dumps({"ordinary": candidate}).replace("-", r"\u002d"))

    finding = find_credential_material(decoded, _NO_DECLARED_PATHS)

    assert finding is not None
    assert finding.category == "token_shape"


def test_unpaired_unicode_surrogates_do_not_escape_the_bounded_detector() -> None:
    assert find_credential_material({"ordinary": "\ud800"}, _NO_DECLARED_PATHS) is None

    policy = CredentialTraversalPolicy(declared_credential_paths=(), max_string_bytes=3)
    oversized = find_credential_material({"ordinary": "\ud800" * 4}, policy)
    assert oversized is not None
    assert oversized.category == "traversal_limit"


@pytest.mark.parametrize(
    "value",
    [
        "Use https://example.test/docs?topic=authentication",
        "This prose mentions token count and password length.",
        "person@example.test",
        "123-45-6789",
        "4111-1111-1111-1111",
        base64.b64encode(b"ordinary opaque content").decode(),
        "736b2d6f70617175652d6279746573",
        {"left": "sk-", "right": "a" * 24},
    ],
)
def test_out_of_scope_and_false_positive_controls_are_allowed(value: object) -> None:
    assert find_credential_material(value, _NO_DECLARED_PATHS) is None


def test_traversal_limits_cycles_and_non_json_objects_fail_closed_without_repr() -> None:
    too_deep: object = "leaf"
    for _ in range(4):
        too_deep = [too_deep]
    depth_policy = CredentialTraversalPolicy(declared_credential_paths=(), max_depth=2)
    depth_finding = find_credential_material(too_deep, depth_policy)
    assert depth_finding is not None
    assert depth_finding.category == "traversal_limit"

    cyclic: list[object] = []
    cyclic.append(cyclic)
    cycle_finding = find_credential_material(cyclic, _NO_DECLARED_PATHS)
    assert cycle_finding is not None
    assert cycle_finding.category == "unsupported_value"

    class ReprExplodes:
        def __repr__(self) -> str:
            raise AssertionError("detector must not render foreign values")

    object_finding = find_credential_material(ReprExplodes(), _NO_DECLARED_PATHS)
    assert object_finding is not None
    assert object_finding.category == "unsupported_value"


@pytest.mark.parametrize(
    ("value", "policy"),
    [
        ({str(index): index for index in range(3)}, CredentialTraversalPolicy(declared_credential_paths=(), max_width=2)),
        ({"a": [1, 2]}, CredentialTraversalPolicy(declared_credential_paths=(), max_nodes=2)),
        ({"ordinary": "abcd"}, CredentialTraversalPolicy(declared_credential_paths=(), max_string_bytes=3)),
    ],
)
def test_each_resource_budget_fails_closed(value: object, policy: CredentialTraversalPolicy) -> None:
    finding = find_credential_material(value, policy)

    assert finding is not None
    assert finding.category == "traversal_limit"


def test_audit_scrub_uses_fixed_whole_value_sentinel_and_handles_cycles() -> None:
    secret = _openai_key("sk-")
    cyclic: list[object] = [secret]
    cyclic.append(cyclic)

    scrubbed = scrub_credential_material({"ordinary": secret, "password": "short", "cycle": cyclic})

    assert scrubbed["ordinary"] == REDACTED_CREDENTIAL_TEXT
    assert scrubbed["password"] == "short"
    assert scrubbed["cycle"] == [REDACTED_CREDENTIAL_TEXT, REDACTED_CREDENTIAL_TEXT]
    assert secret not in repr(scrubbed)


def test_findings_carry_the_detector_version() -> None:
    finding = find_credential_material(_openai_key(), _NO_DECLARED_PATHS)

    assert CREDENTIAL_DETECTOR_VERSION == "4"
    assert finding is not None
    assert finding.detector_version == "4"


def test_credential_findings_and_field_checks_expose_only_live_inputs() -> None:
    assert "field_suffix" not in CredentialMaterialFinding.__annotations__
    assert tuple(inspect.signature(is_secret_field).parameters) == ("field_name",)
