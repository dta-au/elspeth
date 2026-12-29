"""Contract tests for the bounded control-plane credential detector."""

from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import urlparse

import pytest

from elspeth.contracts.credential_material import (
    CREDENTIAL_DETECTOR_VERSION,
    CREDENTIAL_PATTERNS,
    REDACTED_CREDENTIAL_TEXT,
    CredentialTraversalPolicy,
    find_credential_material,
    scrub_credential_material,
)


def _openai_key(marker: str = "sk-proj-", fill: str = "a") -> str:
    return marker + fill * 20 + "T3Bl" + "bkFJ" + fill.upper() * 20


def _token_examples() -> dict[str, str]:
    web_token = "eyJ" + "a" * 14 + "." + "eyJ" + "b" * 14 + "." + "c" * 20
    slack_groups = "123-456-ABCDEF"
    return {
        "openai_project_key": _openai_key(),
        "openai_service_account_key": _openai_key("sk-svcacct-"),
        "openai_service_key": _openai_key("sk-service-"),
        "openai_admin_key": _openai_key("sk-admin-"),
        "openai_key": _openai_key("sk-"),
        "anthropic_api_key": "sk-ant-api03-" + "a" * 93 + "AA",
        "anthropic_admin_key": "sk-ant-admin01-" + "b" * 93 + "AA",
        "anthropic_token": "sk-ant-" + "oat01" + "-" + "c" * 80,
        "openrouter_key": "sk-or-v1-" + "d" * 40,
        "github_server_token": "ghs_" + "12345" + "_" + web_token,
        "github_fine_grained_pat": "github_pat_" + "e" * 82,
        **{f"github_{prefix}_token": prefix + "_" + "f" * 36 for prefix in ("ghp", "gho", "ghu", "ghs", "ghr")},
        "google_api_key": "AIza" + "g" * 35,
        **{f"aws_{prefix.lower()}_access_key": prefix + "A2" * 8 for prefix in ("AKIA", "ASIA", "ABIA", "ACCA")},
        "slack_extended_app_token": "xoxe.xapp-1-AbCd-2345-aabbcc",
        "slack_app_token": "xapp-1-AbCd-2345-aabbcc",
        "slack_workflow_token": "xwfp-" + slack_groups,
        "slack_xoxb_token": "xoxb-" + "1234567890" + "-" + "aB3x" * 6,
        "slack_xoxp_token": "xoxp-1-" + "aB3x" * 6,
        "slack_xoxa_token": "xoxa-1-" + "aB3x" * 6,
        "slack_xoxr_token": "xoxr-1-" + "aB3x" * 6,
        "slack_xoxe_token": "xoxe-1-" + "aB3x" * 24,
        "slack_rotated_bot_token": "xoxe.xoxb-1-" + "aB3x" * 24,
        "slack_rotated_user_token": "xoxe.xoxp-1-" + "aB3x" * 24,
        "oauth_web_token": web_token,
        "azure_storage_key": "a" * 76 + "+ASt" + "b" * 5 + "A" + "==",
        "azure_function_key": "a" * 20 + "-" + "a" * 23 + "AzFu" + "b" * 5 + "Q" + "==",
        "azure_cosmos_key": "a" * 76 + "ACDb" + "b" * 5 + "g" + "==",
        "azure_batch_key": "a" * 76 + "+ABa" + "b" * 5 + "w" + "==",
        "azure_service_bus_key": "a" * 33 + "+ASb" + "A" + "b" * 5 + "=",
        "azure_event_hubs_key": "a" * 33 + "+AEh" + "P" + "b" * 5 + "=",
        "azure_search_key": "a" * 42 + "AzSe" + "A" + "b" * 5,
        "azure_container_registry_key": "a" * 42 + "+ACR" + "D" + "b" * 5,
        "azure_ad_client_secret": "aB7" + "7Q~" + "cD9_" * 8,
        "authorization_bearer": "Authorization: Bearer " + "z" * 24,
    }


@pytest.mark.parametrize(
    ("value", "category"),
    [
        (_token_examples()["aws_akia_access_key"], "token_shape"),
        (_token_examples()["authorization_bearer"], "token_shape"),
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
    finding = find_credential_material({"ordinary": [{"nested": value}]})

    assert finding is not None
    assert finding.category == category
    assert value not in repr(finding)


def test_every_registered_token_pattern_has_a_positive_control() -> None:
    examples = _token_examples()
    assert set(examples) == {credential_pattern.name for credential_pattern in CREDENTIAL_PATTERNS}
    for credential_pattern in CREDENTIAL_PATTERNS:
        assert credential_pattern.pattern.search(examples[credential_pattern.name]) is not None, credential_pattern.name
        assert find_credential_material(examples[credential_pattern.name]) is not None, credential_pattern.name


@pytest.mark.parametrize("candidate", _token_examples().values())
@pytest.mark.parametrize("context", ["alone", "sentence", "json", "equals"])
def test_each_maker_is_found_at_an_allowed_left_boundary(candidate: str, context: str) -> None:
    value = {
        "alone": candidate,
        "sentence": f"Use {candidate} for this synthetic test.",
        "json": json.dumps({"value": candidate}),
        "equals": f"value={candidate}",
    }[context]

    assert find_credential_material(value) is not None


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
        assert find_credential_material(value) is None, value


def test_azure_ad_client_secret_shape_does_not_match_ordinary_text() -> None:
    ordinary = "The design has 7Q~ as a notation, but it does not put that marker at the maker's fixed position inside a client secret."

    assert find_credential_material(ordinary) is None


@pytest.mark.parametrize("written_blank", (r"\n", r"\r", r"\t"))
def test_written_blank_is_an_allowed_left_boundary_without_decoding(written_blank: str) -> None:
    candidate = _token_examples()["github_ghp_token"]

    assert find_credential_material(written_blank + candidate) is not None
    assert find_credential_material("n" + candidate) is None


@pytest.mark.parametrize(
    "candidate",
    [
        _token_examples()["github_ghp_token"],
        _token_examples()["openrouter_key"],
        _token_examples()["slack_xoxe_token"],
    ],
)
@pytest.mark.parametrize("suffix", ("_", "-prod"))
def test_open_length_formats_do_not_need_a_right_boundary(candidate: str, suffix: str) -> None:
    assert find_credential_material(candidate + suffix) is not None


@pytest.mark.parametrize("suffix", ("_", "-", ".", ","))
def test_fixed_length_formats_accept_non_alphanumeric_suffixes(suffix: str) -> None:
    assert find_credential_material(_token_examples()["aws_akia_access_key"] + suffix) is not None


@pytest.mark.parametrize("suffix", ("a", "7"))
def test_fixed_length_formats_reject_an_alphanumeric_suffix(suffix: str) -> None:
    assert find_credential_material(_token_examples()["aws_akia_access_key"] + suffix) is None


@pytest.mark.parametrize(
    "value",
    [
        "Proxy-Authorization: Bearer " + "aB3x" * 10,
        json.dumps(json.dumps({"Authorization": "Bearer " + "aB3x" * 10})),
    ],
)
def test_authorization_bearer_forms_behind_supported_headers_are_found(value: str) -> None:
    finding = find_credential_material(value)

    assert finding is not None
    assert finding.pattern_name == "authorization_bearer"


def test_base64_without_an_azure_marker_is_ordinary_except_in_a_declared_secret_field() -> None:
    value = "a" * 86 + "=="

    assert find_credential_material(value) is None
    finding = find_credential_material({"secret_key": value})
    assert finding is not None
    assert finding.category == "credential_field"
    assert finding.field_name == "secret_key"


@pytest.mark.parametrize("key", ["api_key", "API-KEY", "nested_token", "connection_string"])
@pytest.mark.parametrize("value", ["literal", 1, False, ["literal"], {"nested": "literal"}])
def test_non_empty_values_under_credential_fields_are_refused(key: str, value: object) -> None:
    finding = find_credential_material({"options": {key: value}})

    assert finding is not None
    assert finding.category == "credential_field"


def test_exact_managed_references_are_allowed_but_literal_fallback_is_not() -> None:
    policy = CredentialTraversalPolicy(env_ref_names={"SERVICE_TOKEN"})

    assert find_credential_material({"api_key": {"secret_ref": "SERVICE_TOKEN"}}, policy) is None
    assert find_credential_material({"api_key": {"secret_ref": "SERVICE_TOKEN", "secret_scope": "user"}}, policy) is None
    assert find_credential_material({"api_key": "${SERVICE_TOKEN}"}, policy) is None
    fallback = "${SERVICE_TOKEN:-sk-" + "a" * 24 + "}"
    finding = find_credential_material({"api_key": fallback}, policy)
    assert finding is not None
    assert finding.category == "credential_field"


def test_managed_reference_contents_are_bounded_and_scanned() -> None:
    token = "ghp_" + "a" * 36

    token_finding = find_credential_material({"api_key": {"secret_ref": token}})
    oversized_finding = find_credential_material({"api_key": {"secret_ref": "a" * 500}}, CredentialTraversalPolicy(max_string_bytes=16))

    assert token_finding is not None
    assert token_finding.category == "token_shape"
    assert token not in repr(token_finding)
    assert oversized_finding is not None
    assert oversized_finding.category == "traversal_limit"


@pytest.mark.parametrize("key", ["access_token", "accessToken", "access-token", "custom-token"])
def test_separator_normalized_credential_fields_are_refused_and_scrubbed(key: str) -> None:
    value = {key: "low-entropy-secret"}

    finding = find_credential_material(value)

    assert finding is not None
    assert finding.category == "credential_field"
    assert scrub_credential_material(value) == {key: REDACTED_CREDENTIAL_TEXT}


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
    finding = find_credential_material({"api_key": value}, CredentialTraversalPolicy(env_ref_names={"SERVICE_TOKEN"}))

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
        )
        is None
    )


def test_mapping_keys_are_scanned_without_returning_the_key() -> None:
    secret_key = _openai_key("sk-")
    finding = find_credential_material({secret_key: "ordinary"})

    assert finding is not None
    assert finding.location == "mapping_key"
    assert secret_key not in repr(finding)


def test_single_url_decode_does_not_become_recursive_decode() -> None:
    once_encoded = "https://example.test/path?api%5Fkey=value"
    twice_encoded = "https://example.test/path?api%255Fkey=value"

    assert find_credential_material(once_encoded) is not None
    assert find_credential_material(twice_encoded) is None


def test_once_decoded_url_values_are_scanned_for_token_shapes() -> None:
    candidate = _openai_key()
    once_encoded = candidate.replace("-", "%2D")

    finding = find_credential_material(f"https://example.test/path?ordinary={once_encoded}")

    assert finding is not None
    assert finding.category == "sensitive_url_parameter"


def test_a_rejected_http_url_without_a_credential_is_no_finding_and_is_scrubbed() -> None:
    malformed = "http://["

    assert find_credential_material(malformed) is None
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
    finding = find_credential_material(value)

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

    finding = find_credential_material(value)

    assert finding is not None
    assert finding.category == category


@pytest.mark.parametrize("value", ["ref://[section: 2", "http://[db/x and port: 5432"])
def test_text_the_url_parser_rejects_without_credentials_is_admitted(value: str) -> None:
    with pytest.raises(ValueError):
        urlparse(value)

    assert find_credential_material(value) is None


def test_an_over_long_secret_reference_is_a_literal_in_a_credential_field() -> None:
    finding = find_credential_material({"api_key": {"secret_ref": "a" * 300}})

    assert finding is not None
    assert finding.category == "credential_field"


def test_json_escapes_are_scanned_after_the_owner_decodes_them() -> None:
    candidate = _openai_key()
    decoded = json.loads(json.dumps({"ordinary": candidate}).replace("-", r"\u002d"))

    finding = find_credential_material(decoded)

    assert finding is not None
    assert finding.category == "token_shape"


def test_unpaired_unicode_surrogates_do_not_escape_the_bounded_detector() -> None:
    assert find_credential_material({"ordinary": "\ud800"}) is None

    oversized = find_credential_material({"ordinary": "\ud800" * 4}, CredentialTraversalPolicy(max_string_bytes=3))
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
    assert find_credential_material(value) is None


def test_traversal_limits_cycles_and_non_json_objects_fail_closed_without_repr() -> None:
    too_deep: object = "leaf"
    for _ in range(4):
        too_deep = [too_deep]
    depth_finding = find_credential_material(too_deep, CredentialTraversalPolicy(max_depth=2))
    assert depth_finding is not None
    assert depth_finding.category == "traversal_limit"

    cyclic: list[object] = []
    cyclic.append(cyclic)
    cycle_finding = find_credential_material(cyclic)
    assert cycle_finding is not None
    assert cycle_finding.category == "unsupported_value"

    class ReprExplodes:
        def __repr__(self) -> str:
            raise AssertionError("detector must not render foreign values")

    object_finding = find_credential_material(ReprExplodes())
    assert object_finding is not None
    assert object_finding.category == "unsupported_value"


@pytest.mark.parametrize(
    ("value", "policy"),
    [
        ({str(index): index for index in range(3)}, CredentialTraversalPolicy(max_width=2)),
        ({"a": [1, 2]}, CredentialTraversalPolicy(max_nodes=2)),
        ({"ordinary": "abcd"}, CredentialTraversalPolicy(max_string_bytes=3)),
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
    assert scrubbed["password"] == REDACTED_CREDENTIAL_TEXT
    assert scrubbed["cycle"] == [REDACTED_CREDENTIAL_TEXT, REDACTED_CREDENTIAL_TEXT]
    assert secret not in repr(scrubbed)


def test_findings_carry_the_detector_version() -> None:
    finding = find_credential_material(_openai_key())

    assert CREDENTIAL_DETECTOR_VERSION == "4"
    assert finding is not None
    assert finding.detector_version == "4"
