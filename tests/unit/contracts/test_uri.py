"""RFC 3986 component boundaries and original spelling."""

import pytest

from elspeth.contracts.uri import parse_uri_reference, resolve_uri_reference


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


@pytest.mark.parametrize("host", ["fe80::1%eth0", "fe80::1%25eth0"])
def test_scoped_link_host(host: str) -> None:
    target = parse_uri_reference(f"//[{host}]/", allow_scoped_host=True)
    assert target.host_kind == "scoped"
    assert target.host == host
    assert target.authority == f"[{host}]"


@pytest.mark.parametrize("host", ["fe80::1%", "fe80::1%25", "fe80::1%a b", "invalid%eth0"])
def test_invalid_scoped_link_host(host: str) -> None:
    with pytest.raises(ValueError):
        parse_uri_reference(f"//[{host}]/", allow_scoped_host=True)


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("g", "https://a/b/c/g"),
        ("g//h", "https://a/b/c/g//h"),
        ("../g;x=1", "https://a/b/g;x=1"),
        ("g;z/../h;", "https://a/b/c/h;"),
        ("../../../../g", "https://a/g"),
        ("g/../.", "https://a/b/c/"),
        ("/a///./x/..", "https://a/a///"),
        ("?q=a%20b&x=1&x=2", "https://a/b/c/d;p?q=a%20b&x=1&x=2"),
        ("?", "https://a/b/c/d;p?"),
        ("#top", "https://a/b/c/d;p?q"),
        ("", "https://a/b/c/d;p?q"),
        ("//[::1]:8443/a%2Fb", "https://[::1]:8443/a%2Fb"),
        ("HTTP://user@b:80/x/./y#s", "HTTP://user@b:80/x/y"),
    ],
)
def test_resolve_preserves_components_and_removes_fragment(target: str, expected: str) -> None:
    base = parse_uri_reference("https://a/b/c/d;p?q")
    assert resolve_uri_reference(base, parse_uri_reference(target)) == parse_uri_reference(expected)
