"""Tests for shared HMAC header fingerprinting utilities.

Covers all branches exhaustively per the spec:
- fingerprint_headers: no key + non-dev → FrameworkBugError, no key + dev → removed,
  key present → HMAC fingerprint
- is_sensitive_header: exact match, word match, x-prefix match, non-sensitive
- filter_response_headers: sensitive removed, non-sensitive kept
"""

from __future__ import annotations

import hashlib
import hmac
import os
import urllib.parse
from unittest.mock import patch

import httpx
import pytest

from elspeth.contracts import audited_url as address_cleaner
from elspeth.contracts.audited_url import SENSITIVE_HEADER_WORDS, SENSITIVE_HEADERS_EXACT, fingerprint_url
from elspeth.contracts.errors import FrameworkBugError
from elspeth.plugins.infrastructure.clients import fingerprinting
from elspeth.plugins.infrastructure.clients.fingerprinting import (
    filter_response_headers,
    fingerprint_headers,
    fingerprint_params,
    is_sensitive_header,
)


@pytest.mark.parametrize(
    ("limited", "limit"),
    [
        ("</" + "x" * 4096 + ">; rel=next", "AUDIT_BOUND"),
        ("</x>; rel=version-history", "LINK_RELATION"),
        ("</x>; rel=prev; type=opaque", "LINK_PARAMETERS"),
        ("</x>;\trel=prev", "LINK_WHITESPACE"),
        ("</x?cursor=x>; rel=prev", "CAPABILITY_QUERY"),
        ("</x?" + "&".join(["x=1"] * 257) + ">; rel=prev", "QUERY_FIELDS"),
        ("</x?=2>; rel=prev", "EMPTY_QUERY_KEY"),
        ("<//user@a.example/x>; rel=prev", "REPLAY_UNSAFE"),
    ],
    ids=lambda value: value if value.isupper() else "link",
)
def test_per_value_retention(limited: str, limit: str) -> None:
    control = "</x>; rel=next"
    raw = limited + ", " + control
    assessment = fingerprinting.assess_links(raw)
    verdict, kept = assessment.evidence
    assert isinstance(verdict, fingerprinting.NotRetained) and verdict.limit.name == limit
    assert kept == fingerprinting.Retained(control)
    ignored = {"LINK_RELATION": '</x>; rel="not-retained"', "LINK_PARAMETERS": '</x>; rel="prev"; not-retained'}
    assert assessment.exact is (limit in ignored)
    expected = f"{ignored[limit]}, {control}" if limit in ignored else "<redacted-http-link>"
    assert filter_response_headers({"Link": raw}.items()) == {"Link": expected}


@pytest.mark.parametrize(
    ("raw", "marker"),
    [
        ("</n>; rel", "<redacted-http-link>"),
        ("</é>; rel=next", "<not-retained-non-ascii-header-value>"),
        ('</n>; rel=next; title="é"', '</n>; rel="next"; not-retained'),
    ],
)
def test_link_marker(raw: str, marker: str) -> None:
    assert fingerprinting.safe_link_header_for_audit(raw) == marker


@pytest.mark.parametrize("target", ["/n#part", "/n?a=x%20y#token=word", "#part", "https://a.example/#"])
def test_fragment_of_a_link_is_left_out_of_the_record(target: str) -> None:
    kept = target.partition("#")[0]
    raw = f"</p>; rel=prev,  <{target}>; rel=next, </l>; rel=last, ,"
    assessment = fingerprinting.assess_links(raw)
    assert assessment.exact
    assert assessment.evidence[1] == fingerprinting.Retained(f"<{kept}>; rel=next")
    written = filter_response_headers({"Link": raw}.items())["Link"]
    assert written == raw.replace(target, kept)
    assert fingerprinting.assess_links(written).audited == written


def test_assessment_is_shared_only_for_same_response_field_and_policy() -> None:
    response = httpx.Response(200)
    raw = "</n>; rel=next"
    public = fingerprinting.assess_links(raw, response)
    assert public.exact
    assert fingerprinting.assess_links(raw, response) is public
    assert fingerprinting.assess_links(raw, httpx.Response(200)) is not public
    assert fingerprinting.assess_links(raw, response, honor_development_mode=False) is not public
    assert not fingerprinting.assess_links("</n?cursor=x>; rel=next", response).exact


@pytest.mark.parametrize("scope", ["%eth0", "%25eth0"])
def test_scoped_prev_is_not_retained_and_does_not_discard_public_next(scope: str) -> None:
    raw = f"<https://[fe80::1{scope}]/p>; rel=prev, </n>; rel=next"
    assessment = fingerprinting.assess_links(raw)
    assert assessment.evidence == (
        fingerprinting.NotRetained(fingerprinting.LinkRetention.REPLAY_UNSAFE),
        fingerprinting.Retained("</n>; rel=next"),
    )
    assert not assessment.exact


@pytest.mark.parametrize("allow_raw", ["true", "false"])
@pytest.mark.parametrize("honor", [True, False])
def test_link_development_mode(monkeypatch: pytest.MonkeyPatch, allow_raw: str, honor: bool) -> None:
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", allow_raw)
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    public = "</n?page=2>; rel=next"
    sensitive = "</n?token=abc>; rel=next"
    assert fingerprinting.audited_response_headers({"Link": public}.items(), honor_development_mode=honor).joined() == {"Link": public}
    assert fingerprinting.audited_response_headers({"Link": sensitive}.items(), honor_development_mode=honor).joined() == {
        "Link": "<redacted-http-link>"
    }
    with patch("elspeth.core.security.get_fingerprint_key", side_effect=ValueError("unavailable")) as lookup:
        assert fingerprinting.assess_links(sensitive, honor_development_mode=honor).evidence == (
            fingerprinting.NotRetained(fingerprinting.LinkRetention.CAPABILITY_QUERY),
        )
        lookup.assert_not_called()


@pytest.mark.parametrize(
    "target",
    ["/n?page=2&page=3", "/n?q=a+b", "/n?q=a%20b", "/n?ids=1,2;3", "/n?last", "//[v1.z]/n?page=", "https://[2001:db8::1]:443/n?x=%2F"],
)
def test_link_uses_already_parsed_fields_and_preserves_audit_spelling(target: str) -> None:
    raw = f"<{target}>; rel=next"
    assert fingerprint_url(target, honor_development_mode=False) == target
    with patch.object(address_cleaner, "parse_qsl", wraps=urllib.parse.parse_qsl) as reparse:
        assert fingerprinting.assess_links(raw).exact
        reparse.assert_not_called()


class TestIsSensitiveHeader:
    """Branch coverage for is_sensitive_header()."""

    @pytest.mark.parametrize(
        "header",
        [
            "authorization",
            "Authorization",
            "AUTHORIZATION",
            "proxy-authorization",
            "cookie",
            "x-api-key",
            "api-key",
            "x-auth-token",
            "x-access-token",
            "x-csrf-token",
            "x-xsrf-token",
            "ocp-apim-subscription-key",
            "set-cookie",
            "www-authenticate",
            "proxy-authenticate",
        ],
    )
    def test_exact_match_sensitive(self, header: str) -> None:
        """Headers in SENSITIVE_HEADERS_EXACT are detected (case-insensitive)."""
        assert is_sensitive_header(header) is True

    @pytest.mark.parametrize(
        "header",
        [
            "X-Custom-Auth-Header",  # "auth" as word segment
            "X-Secret-Value",  # "secret" as word segment
            "My-Token-Header",  # "token" as word segment
            "X-Password-Reset",  # "password" as word segment
            "Custom-Credential-Store",  # "credential" as word segment
        ],
    )
    def test_word_match_sensitive(self, header: str) -> None:
        """Headers with sensitive words as delimiter-separated segments are detected."""
        assert is_sensitive_header(header) is True

    @pytest.mark.parametrize(
        "header",
        [
            "xtoken",  # x-prefix + "token" word → sensitive
            "xsecret",  # x-prefix + "secret" word → sensitive
            "xauth",  # x-prefix + "auth" word → sensitive
        ],
    )
    def test_x_prefix_match_sensitive(self, header: str) -> None:
        """Headers starting with 'x' followed by a sensitive word are detected."""
        assert is_sensitive_header(header) is True

    @pytest.mark.parametrize(
        "header",
        [
            "Content-Type",
            "Accept",
            "User-Agent",
            "Cache-Control",
            "X-Request-Id",
            "X-Correlation-Id",
            "X-Author",  # "author" is NOT "auth" — no false positive
            "Monkey-Business",  # "monkey" contains "key" but is not a word match
            "Content-Length",
        ],
    )
    def test_non_sensitive_passthrough(self, header: str) -> None:
        """Non-sensitive headers are correctly identified."""
        assert is_sensitive_header(header) is False

    def test_constants_are_frozensets(self) -> None:
        """Constants are immutable frozensets."""
        assert isinstance(SENSITIVE_HEADERS_EXACT, frozenset)
        assert isinstance(SENSITIVE_HEADER_WORDS, frozenset)
        assert len(SENSITIVE_HEADERS_EXACT) > 0
        assert len(SENSITIVE_HEADER_WORDS) > 0


class TestFingerprintHeaders:
    """Branch coverage for fingerprint_headers()."""

    def test_no_key_non_dev_mode_raises(self) -> None:
        """No fingerprint key + non-dev mode → FrameworkBugError."""
        env = {k: v for k, v in os.environ.items() if k not in ("ELSPETH_FINGERPRINT_KEY", "ELSPETH_ALLOW_RAW_SECRETS")}
        with patch.dict(os.environ, env, clear=True), pytest.raises(FrameworkBugError, match="cannot be fingerprinted"):
            fingerprint_headers({"Authorization": "Bearer token123"})

    def test_no_key_dev_mode_removes_header(self) -> None:
        """No fingerprint key + dev mode → sensitive headers removed entirely."""
        env = {k: v for k, v in os.environ.items() if k != "ELSPETH_FINGERPRINT_KEY"}
        env["ELSPETH_ALLOW_RAW_SECRETS"] = "true"
        with patch.dict(os.environ, env, clear=True):
            result = fingerprint_headers(
                {
                    "Authorization": "Bearer token123",
                    "Content-Type": "application/json",
                }
            )
            assert "Authorization" not in result
            assert result["Content-Type"] == "application/json"

    def test_key_present_fingerprints(self) -> None:
        """Fingerprint key present → HMAC fingerprint applied."""
        env = dict(os.environ)
        env["ELSPETH_FINGERPRINT_KEY"] = "test-key-for-fingerprinting"
        env.pop("ELSPETH_ALLOW_RAW_SECRETS", None)
        with patch.dict(os.environ, env, clear=True):
            result = fingerprint_headers(
                {
                    "Authorization": "Bearer token123",
                    "Content-Type": "application/json",
                }
            )
            assert result["Authorization"].startswith("<fingerprint:")
            assert result["Authorization"].endswith(">")
            assert result["Content-Type"] == "application/json"

    def test_key_present_different_tokens_different_fingerprints(self) -> None:
        """Different credentials produce different fingerprints."""
        env = dict(os.environ)
        env["ELSPETH_FINGERPRINT_KEY"] = "test-key-for-fingerprinting"
        env.pop("ELSPETH_ALLOW_RAW_SECRETS", None)
        with patch.dict(os.environ, env, clear=True):
            result_a = fingerprint_headers({"Authorization": "Bearer token-A"})
            result_b = fingerprint_headers({"Authorization": "Bearer token-B"})
            assert result_a["Authorization"] != result_b["Authorization"]

    def test_no_sensitive_headers_no_key_needed(self) -> None:
        """When no sensitive headers are present, fingerprint key is not required."""
        env = {k: v for k, v in os.environ.items() if k not in ("ELSPETH_FINGERPRINT_KEY", "ELSPETH_ALLOW_RAW_SECRETS")}
        with patch.dict(os.environ, env, clear=True):
            result = fingerprint_headers(
                {
                    "Content-Type": "application/json",
                    "Accept": "text/html",
                }
            )
            assert result == {"Content-Type": "application/json", "Accept": "text/html"}

    def test_empty_headers(self) -> None:
        """Empty headers dict returns empty dict."""
        result = fingerprint_headers({})
        assert result == {}

    def test_configured_row_header_requires_key_outside_dev_mode(self) -> None:
        env = {k: v for k, v in os.environ.items() if k not in ("ELSPETH_FINGERPRINT_KEY", "ELSPETH_ALLOW_RAW_SECRETS")}
        with patch.dict(os.environ, env, clear=True), pytest.raises(FrameworkBugError, match="ELSPETH_FINGERPRINT_KEY"):
            fingerprint_headers({"Accept-Language": "en-AU"}, force_fingerprint_names=frozenset({"accept-language"}))

    @pytest.mark.parametrize("allow_raw", ["false", "true"])
    def test_configured_row_header_hmac_binds_value_without_exposure(self, allow_raw: str) -> None:
        env = dict(os.environ)
        env["ELSPETH_FINGERPRINT_KEY"] = "test-key-for-fingerprinting"
        env["ELSPETH_ALLOW_RAW_SECRETS"] = allow_raw
        with patch.dict(os.environ, env, clear=True):
            first = fingerprint_headers({"Accept-Language": "en-AU"}, force_fingerprint_names=frozenset({"accept-language"}))
            second = fingerprint_headers({"Accept-Language": "en-NZ"}, force_fingerprint_names=frozenset({"accept-language"}))
            repeated = fingerprint_headers({"Accept-Language": "en-AU"}, force_fingerprint_names=frozenset({"accept-language"}))
            os.environ["ELSPETH_FINGERPRINT_KEY"] = "different-test-fingerprint-key"
            changed_key = fingerprint_headers({"Accept-Language": "en-AU"}, force_fingerprint_names=frozenset({"accept-language"}))
        expected = hmac.new(b"test-key-for-fingerprinting", b"en-AU", hashlib.sha256).hexdigest()
        assert first["Accept-Language"] == f"<fingerprint:{expected}>"
        assert repeated == first
        assert first != second
        assert first != changed_key
        assert "en-AU" not in str(first)

    @pytest.mark.parametrize("key", [None, ""])
    @pytest.mark.parametrize("value", ["0000", "0001"])
    @pytest.mark.parametrize("name", ["X-Requested-With", "Authorization"])
    def test_configured_header_dev_mode_requires_hmac_key(self, key: str | None, value: str, name: str) -> None:
        """Development mode must not expose enumerable values through an unkeyed hash."""
        env = {k: v for k, v in os.environ.items() if k != "ELSPETH_FINGERPRINT_KEY"}
        env["ELSPETH_ALLOW_RAW_SECRETS"] = "true"
        if key is not None:
            env["ELSPETH_FINGERPRINT_KEY"] = key
        with patch.dict(os.environ, env, clear=True), pytest.raises(FrameworkBugError, match="ELSPETH_FINGERPRINT_KEY") as error:
            fingerprint_headers({name: value}, force_fingerprint_names=frozenset({name.casefold()}))
        assert value not in str(error.value)


class TestFilterResponseHeaders:
    """Branch coverage for filter_response_headers()."""

    def test_removes_sensitive_headers(self) -> None:
        """Sensitive response headers (cookies, auth challenges) are removed."""
        headers = {
            "Content-Type": "application/json",
            "Set-Cookie": "session=abc123",
            "WWW-Authenticate": "Bearer",
            "X-Request-Id": "req-456",
        }
        result = filter_response_headers(headers.items())
        assert "Set-Cookie" not in result
        assert "WWW-Authenticate" not in result
        assert result["Content-Type"] == "application/json"
        assert result["X-Request-Id"] == "req-456"

    def test_preserves_all_non_sensitive(self) -> None:
        """Non-sensitive headers pass through unchanged."""
        headers = {
            "Content-Type": "text/html",
            "Content-Length": "1024",
            "Cache-Control": "no-cache",
        }
        result = filter_response_headers(headers.items())
        assert result == headers

    def test_sanitizes_credential_bearing_location_header(self) -> None:
        """Redirect targets are URLs, so Location cannot bypass URL fingerprinting."""
        env = dict(os.environ)
        env["ELSPETH_FINGERPRINT_KEY"] = "test-key-for-location-fingerprinting"
        env.pop("ELSPETH_ALLOW_RAW_SECRETS", None)
        location = "https://o'connor:password@download.example.com/blob?token=!!!!&view=summary#access_token=FRAGMENT_SECRET"

        with patch.dict(os.environ, env, clear=True):
            result = filter_response_headers({"Location": location}.items())

        persisted = result["Location"]
        assert "download.example.com/blob" in persisted
        assert "view=summary" in persisted
        assert "token=" in persisted
        assert "o'connor" not in persisted
        assert "password" not in persisted
        assert "!!!!" not in persisted
        assert "FRAGMENT_SECRET" not in persisted

    def test_link_header_preserves_simple_page_links_for_replay(self) -> None:
        link = '</search?SearchText=Acme&page=2>; rel="next", </search?SearchText=Acme&page=3>; rel="last"'
        assert filter_response_headers({"Link": link}.items()) == {"Link": link}

    @pytest.mark.parametrize(
        "link",
        [
            '<https://example.test/search?token=RAW_SECRET>; rel="next"',
            '<https://user:RAW_SECRET@example.test/search?page=2>; rel="next"',
            '<https://example.test/search?cursor=RAW_SECRET>; rel="next"',
        ],
    )
    def test_link_header_redacts_non_replay_safe_values(self, link: str) -> None:
        result = filter_response_headers({"Link": link}.items())
        assert result == {"Link": "<redacted-http-link>"}
        assert "RAW_SECRET" not in str(result)

    @pytest.mark.parametrize("part", ['>; rel="next"; title="RAW_SECRET"', '>; rel="next raw-secret:x"', '#RAW_SECRET>; rel="next"'])
    def test_link_header_leaves_out_what_a_reader_ignores(self, part: str) -> None:
        result = filter_response_headers({"Link": "<https://example.test/search?page=2" + part}.items())["Link"]
        assert result.startswith('<https://example.test/search?page=2>; rel="next')
        assert "secret" not in result.casefold()


class TestFingerprintQueryBounds:
    """Bounds for query redaction at external URL/params boundaries."""

    def test_fingerprint_url_redacts_oversized_query_without_per_value_fingerprints(self) -> None:
        """Oversized URL queries are redacted wholesale before expensive fingerprinting."""
        env = dict(os.environ)
        env["ELSPETH_FINGERPRINT_KEY"] = "test-key-for-fingerprinting"
        env.pop("ELSPETH_ALLOW_RAW_SECRETS", None)
        query = "&".join(f"token=SECRET-{idx}" for idx in range(600))

        with (
            patch.dict(os.environ, env, clear=True),
            patch("elspeth.core.security.secret_fingerprint", side_effect=AssertionError("per-value fingerprint should be skipped")) as fp,
        ):
            result = fingerprint_url(f"https://api.example.com/search?{query}")

        assert result == "https://api.example.com/search?__elspeth_query_redacted=too_many_fields"
        fp.assert_not_called()
        assert "SECRET" not in result
        assert "token" not in result

    def test_fingerprint_params_redacts_oversized_mapping_without_per_value_fingerprints(self) -> None:
        """Oversized explicit query params are redacted wholesale before expensive fingerprinting."""
        env = dict(os.environ)
        env["ELSPETH_FINGERPRINT_KEY"] = "test-key-for-fingerprinting"
        env.pop("ELSPETH_ALLOW_RAW_SECRETS", None)
        params = {f"token-{idx}": f"SECRET-{idx}" for idx in range(600)}

        with (
            patch.dict(os.environ, env, clear=True),
            patch("elspeth.core.security.secret_fingerprint", side_effect=AssertionError("per-value fingerprint should be skipped")) as fp,
        ):
            result = fingerprint_params(params, request_url="https://api.example.com/search")

        assert result == {"__elspeth_query_redacted": "too_many_fields"}
        fp.assert_not_called()

    def test_fingerprint_url_redacts_overlong_query_value_without_fingerprinting(self) -> None:
        """One giant sensitive query value is still over the audit-redaction budget."""
        env = dict(os.environ)
        env["ELSPETH_FINGERPRINT_KEY"] = "test-key-for-fingerprinting"
        env.pop("ELSPETH_ALLOW_RAW_SECRETS", None)
        query = "token=" + ("S" * 10_000)

        with (
            patch.dict(os.environ, env, clear=True),
            patch("elspeth.core.security.secret_fingerprint", side_effect=AssertionError("overlong value should be skipped")) as fp,
        ):
            result = fingerprint_url(f"https://api.example.com/search?{query}")

        assert result == "https://api.example.com/search?__elspeth_query_redacted=too_many_fields"
        fp.assert_not_called()
        assert "S" * 128 not in result

    def test_fingerprint_url_removes_userinfo_and_fragment(self) -> None:
        """Persisted audit URLs must not retain authority credentials or fragments."""
        env = dict(os.environ)
        env["ELSPETH_FINGERPRINT_KEY"] = "test-key-for-fingerprinting"
        env.pop("ELSPETH_ALLOW_RAW_SECRETS", None)

        with patch.dict(os.environ, env, clear=True):
            result = fingerprint_url("https://alice:password@example.com:8443/data?token=SECRET&view=full#access_token=FRAGMENT_SECRET")

        parsed = urllib.parse.urlsplit(result)
        assert parsed.username is None
        assert parsed.password is None
        assert parsed.netloc == "example.com:8443"
        assert parsed.fragment == ""
        assert urllib.parse.parse_qs(parsed.query)["view"] == ["full"]
        assert urllib.parse.parse_qs(parsed.query)["token"][0].startswith("<fingerprint:")
        assert "password" not in result
        assert "SECRET" not in result
        assert "FRAGMENT_SECRET" not in result


@pytest.mark.parametrize("name", ["token", "cursor"])
def test_a_link_name_after_a_semicolon_is_judged(name: str) -> None:
    found = fingerprinting.assess_links(f"</x?a=1;{name}=value-1>; rel=next").evidence
    assert found == (fingerprinting.NotRetained(fingerprinting.LinkRetention.CAPABILITY_QUERY),)
