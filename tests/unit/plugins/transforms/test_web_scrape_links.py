"""Admission of links discovered in untrusted HTML before row persistence."""

from unittest.mock import patch

import pytest

from elspeth.core.security.web import parse_http_origin
from elspeth.plugins.transforms.web_scrape_links import parse_html_reference, resolve_discovered_href


def test_relative_href_uses_final_response_url_and_strips_fragment() -> None:
    with patch("socket.getaddrinfo", side_effect=AssertionError("link normalization must not resolve DNS")):
        result = resolve_discovered_href(
            "../detail/42?view=full#staff",
            base_url="https://register.example.gov/search/results/page?search=old",
            allowed_origins=(parse_http_origin("https://register.example.gov"),),
            allowed_ranges=(),
        )
    assert result == "https://register.example.gov/search/detail/42?view=full"


def test_html_reference_uses_transport_encoding_for_internationalized_host() -> None:
    result = resolve_discovered_href(
        "//exämple.org/étage//2;v?x=%ff&y=海",
        base_url="https://register.example.gov/list",
        allowed_origins=(parse_http_origin("https://xn--exmple-cua.org"),),
        allowed_ranges=(),
    )
    assert result == "https://xn--exmple-cua.org/%C3%A9tage//2;v?x=%ff&y=%E6%B5%B7"


@pytest.mark.parametrize("href", ["/" + "x" * 8192, "/?" + "x" * 4097, "/?" + "&".join(["a=1"] * 257)])
def test_html_reference_applies_budgets_before_field_allocation(href: str) -> None:
    with patch("elspeth.contracts.uri.parse_qsl", side_effect=AssertionError("allocated fields before checking limits")) as fields:
        with pytest.raises(ValueError, match=r"exceeds|too many"):
            parse_html_reference(href)
        fields.assert_not_called()


@pytest.mark.parametrize(
    ("href", "allowed_origin"),
    [
        ("https://other.example.gov/detail/42", "https://register.example.gov"),
        ("//other.example.gov/detail/42", "https://register.example.gov"),
        ("javascript:alert(1)", "https://register.example.gov"),
        ("https://user:pass@register.example.gov/detail/42", "https://register.example.gov"),
        ("http://169.254.169.254/latest/meta-data/", "http://169.254.169.254"),
        ("/detail/42?access_token=secret-value", "https://register.example.gov"),
        ("/detail/42?x=1;access_token=secret-value", "https://register.example.gov"),
        ("/detail/42\r\nHost: other.example.gov", "https://register.example.gov"),
    ],
)
def test_discovered_href_refuses_off_policy_and_secret_targets_without_echo(href: str, allowed_origin: str) -> None:
    with pytest.raises(ValueError) as caught:
        resolve_discovered_href(
            href,
            base_url="https://register.example.gov/search/results",
            allowed_origins=(parse_http_origin(allowed_origin),),
            allowed_ranges=(),
        )
    assert href not in str(caught.value)
    assert "secret-value" not in str(caught.value)


def test_discovered_href_requires_declared_origin() -> None:
    with pytest.raises(ValueError, match="allowed_origins"):
        resolve_discovered_href(
            "/detail/42",
            base_url="https://register.example.gov/search/results",
            allowed_origins=(),
            allowed_ranges=(),
        )


def test_discovered_href_uses_the_address_and_raw_value_rule() -> None:
    key_core = ("aB3-" * 11) + "AzFu" + "b1234Q"
    assert len(key_core) == 54
    cases = [
        ("https://app.azurewebsites.net/run?code=x", "https://app.azurewebsites.net", False),
        (f"/run?code={key_core}==", "https://register.example.gov", False),
        ("/countries?code=US", "https://register.example.gov", True),
    ]
    for href, origin, retained in cases:
        if retained:
            assert (
                resolve_discovered_href(
                    href,
                    base_url=f"{origin}/start",
                    allowed_origins=(parse_http_origin(origin),),
                    allowed_ranges=(),
                )
                == f"{origin}{href}"
            )
        else:
            with pytest.raises(ValueError):
                resolve_discovered_href(
                    href,
                    base_url=f"{origin}/start",
                    allowed_origins=(parse_http_origin(origin),),
                    allowed_ranges=(),
                )
