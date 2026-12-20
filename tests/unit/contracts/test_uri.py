"""RFC 3986 component boundaries and original spelling."""

import pytest

from elspeth.contracts.uri import parse_uri_reference


def test_uri_components() -> None:
    raw = "HTTP://me@[::1]:0080/a%20b?x=a,b&x=2#"
    uri = parse_uri_reference(raw)
    assert uri.raw == raw
    assert (uri.scheme, uri.userinfo, uri.host_kind, uri.host, uri.port) == ("HTTP", "me", "ipv6", "::1", "0080")
    assert (uri.path, uri.query, uri.fragment) == ("/a%20b", "x=a,b&x=2", "")
    assert uri.fields == (("x", "a,b"), ("x", "2"))
    assert uri.field_count == 2 and uri.query_has_comma


def test_relative_and_empty_components() -> None:
    assert parse_uri_reference("../a:b").query is None
    assert parse_uri_reference("?").query == ""
    assert parse_uri_reference("").fragment is None
    assert parse_uri_reference("//[v1.z]:").host_kind == "future"
    assert parse_uri_reference("//host:").port == ""


@pytest.mark.parametrize("raw", ["/bad%", "1:x", "//host:abc", "//[x]", "//[::1%25zone]", "/a b", "?a=%xx", "#f#f"])
def test_invalid_uri(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_uri_reference(raw)
