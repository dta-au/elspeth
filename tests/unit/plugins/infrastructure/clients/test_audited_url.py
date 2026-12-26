"""What the audit record may hold of a URL.

``audited_url_cases.jsonl`` holds the answer for each kind of URL. A hidden
case has to give the same text for ever. A fragment is always left out, and
that alone hides nothing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote_plus, urlencode, urlsplit, urlunsplit

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import tests.fixtures
from elspeth.contracts.audited_url import (
    MAX_AUDIT_QUERY_CHARS,
    MAX_AUDIT_QUERY_FIELDS,
    MAX_AUDIT_QUERY_FINGERPRINTS,
    SENSITIVE_HEADERS_EXACT,
    SENSITIVE_QUERY_PARAM_WORDS,
    AuditedURL,
    audited_url,
    clean_url,
    fingerprint_url,
    is_sensitive_query_param,
)
from elspeth.contracts.errors import FrameworkBugError
from elspeth.core.security import secret_fingerprint
from elspeth.plugins.infrastructure.clients.fingerprinting import assess_links, fingerprint_params

_KEY = "test-key-for-fingerprinting"
_CASES = [json.loads(line) for line in Path(tests.fixtures.__path__[0], "audited_url_cases.jsonl").read_text().splitlines()]
_NAMES = sorted(SENSITIVE_QUERY_PARAM_WORDS | SENSITIVE_HEADERS_EXACT)
_VALUE = "raw-value-7"


def _function_key(*, separator: str = "-") -> str:
    value = (f"aB3{separator}" * 13) + "xy"
    assert len(value) == 54
    return value + "=="


def _cleaned_forms(url: str) -> tuple[AuditedURL, AuditedURL]:
    return audited_url(url), clean_url(url, lambda _name, _value: "<withheld>", bounded=True)


def _assert_hidden(url: str) -> None:
    recorded, cleaned = _cleaned_forms(url)
    assert recorded.withheld and cleaned.withheld
    assert recorded.value.rpartition("=")[2].startswith("%3Cfingerprint%3A")
    assert cleaned.value.endswith("=%3Cwithheld%3E")


def _assert_readable(url: str) -> None:
    for found in _cleaned_forms(url):
        assert found == AuditedURL(url, withheld=False, rewritten=False)


@pytest.fixture(autouse=True)
def _with_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", _KEY)
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)


def _set_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    if mode == "no_key":
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
    if mode in ("raw", "strict"):
        monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")


@pytest.mark.parametrize("mode", ["key", "raw", "strict", "no_key"])
@pytest.mark.parametrize("kind", ["hidden", "control", "shown"])
def test_answers_for_the_recorded_cases(monkeypatch: pytest.MonkeyPatch, kind: str, mode: str) -> None:
    _set_mode(monkeypatch, mode)
    cases = [case for case in _CASES if case["kind"] == kind and mode in case]
    assert len(cases) >= {"hidden": 69, "control": 11, "shown": 27}[kind]
    for case in cases:
        expected = {"value": case["url"].partition("#")[0]} if kind == "shown" else case[mode]
        answer: dict[str, Any]
        try:
            found = audited_url(case["url"], honor_development_mode=mode != "strict")
        except FrameworkBugError as error:
            answer = {"error": "FrameworkBugError", "text": str(error)}
        else:
            answer = {"value": found.value}
            assert found.hidden is (kind != "shown"), case["name"]
        assert answer == expected, case["name"]


@pytest.mark.parametrize("char", ["\u200c", "\u200d", "\u200b", "\u00a0", "\x1b", "\x7f"])
@pytest.mark.parametrize("form", ["https://a.example/p{}q", "https://a.example/p{}?a=x%20y", "https://a{}b.example/p", "/p{}"])
def test_an_unprintable_character_that_stays_hides_nothing(form: str, char: str) -> None:
    url = form.format(char)
    assert audited_url(url) == AuditedURL(url, withheld=False, rewritten=False)
    more = "&" if "?" in url else "?"
    for hidden in (f"{url}{more}a={char}", f"\n{url}", f"{url}{more}token={_VALUE}"):
        found = audited_url(hidden)
        assert found.hidden and _VALUE not in found.value


def test_an_address_that_only_reads_as_one_without_a_character_is_not_kept() -> None:
    url = f"https\x01://u:{_VALUE}@[a.example/p"
    assert audited_url(url) == AuditedURL("<redacted-http-url>", withheld=True, rewritten=False)


def test_an_unreadable_host_is_not_a_function_host() -> None:
    url = "https://[invalid/run?code=x"
    with pytest.raises(ValueError):
        audited_url(url)
    assert fingerprint_params({"code": "x"}, request_url=url) == {"code": "x"}


@pytest.mark.parametrize(
    ("authority", "name"),
    [
        ("azurewebsites.net", "code"),
        ("app.azurewebsites.net", "code"),
        ("APP.AZUREWEBSITES.NET", "code"),
        ("app.azurewebsites.net:8443", "code"),
        ("app.azurewebsites.net.", "code"),
        ("deep.app.azurewebsites.net", "code"),
        ("app.azurewebsites.net", "%63ode"),
        ("app.azurewebsites.net", "CODE"),
        ("azurewebsites.us", "code"),
        ("app.azurewebsites.us", "code"),
        ("chinacloudsites.cn", "code"),
        ("app.chinacloudsites.cn", "code"),
    ],
)
def test_code_is_hidden_on_a_function_host(authority: str, name: str) -> None:
    _assert_hidden(f"https://{authority}/api/f?{name}=x")


@pytest.mark.parametrize(
    "authority",
    [
        "notazurewebsites.net",
        "azurewebsites.net.example.org",
        "notazurewebsites.us",
        "azurewebsites.us.example.org",
        "notchinacloudsites.cn",
        "chinacloudsites.cn.example.org",
    ],
)
def test_code_is_readable_on_another_host(authority: str) -> None:
    _assert_readable(f"https://{authority}/api/f?code=x")


def test_an_ordinary_code_is_readable_on_another_host() -> None:
    _assert_readable("https://api.example.org/countries?code=US")


def test_function_key_forms_are_hidden_on_another_host() -> None:
    key = _function_key()
    plus_key = _function_key(separator="+")
    encoded = "".join(f"%{ord(char):02X}" for char in key)
    values = [
        key,
        encoded,
        plus_key,
        plus_key.replace("+", "%2B"),
        f"{key[:-2]}%3D%3D",
    ]
    for value in values:
        _assert_hidden(f"https://api.example.org/run?code={value}")


def test_other_code_forms_are_readable_on_another_host() -> None:
    core = _function_key()[:-2]
    values = [
        "US",
        "O" * 60,
        "L" * 64,
        f"{core[:-1]}==",
        f"{core}z==",
        f"{core}=",
    ]
    for value in values:
        _assert_readable(f"https://api.example.org/run?code={value}")


@pytest.mark.parametrize("query", ["code={key};x=1", "x=1;code={key}"])
def test_a_function_key_code_next_to_a_semicolon_is_hidden(query: str) -> None:
    key = _function_key()
    _assert_hidden(f"https://api.example.org/run?{query.format(key=key)}")


def test_too_many_codes_on_a_function_host_hide_the_whole_query() -> None:
    query = "&".join(f"code={index}" for index in range(MAX_AUDIT_QUERY_FINGERPRINTS + 1))
    expected = "https://app.azurewebsites.net/run?__elspeth_query_redacted=too_many_fields"
    for found in _cleaned_forms(f"https://app.azurewebsites.net/run?{query}"):
        assert found == AuditedURL(expected, withheld=True, rewritten=False)


@pytest.mark.parametrize("name", ["jwt", "JWT", "%6Awt"])
def test_jwt_is_hidden(name: str) -> None:
    _assert_hidden(f"https://api.example.org/run?{name}=value")


@pytest.mark.parametrize("name", ["jwt_id", "my-jwt", "jwts"])
def test_only_the_exact_jwt_name_is_sensitive(name: str) -> None:
    assert not is_sensitive_query_param(name)
    _assert_readable(f"https://api.example.org/run?{name}=value")


def test_separate_request_parameters_use_the_address_and_value_rule() -> None:
    key = _function_key()
    cases = [
        ("https://app.azurewebsites.net/run", "code", "x", True),
        ("https://api.example.org/run", "code", key, True),
        ("https://api.example.org/run", "jwt", "value", True),
        ("https://notazurewebsites.net/run", "code", "x", False),
        ("https://api.example.org/run", "code", "US", False),
        ("https://api.example.org/run", "jwt_id", "value", False),
    ]
    for request_url, name, value, sensitive in cases:
        found = fingerprint_params({name: value}, request_url=request_url)
        assert found is not None
        if sensitive:
            recorded = found[name]
            assert isinstance(recorded, str)
            assert recorded.startswith("<fingerprint:")
            assert value not in recorded
        else:
            assert found == {name: value}


def test_link_retention_uses_the_address_and_raw_value_rule() -> None:
    key = _function_key()
    cases = [
        ("https://app.azurewebsites.net/run?code=x", False),
        (f"/run?code={key}", False),
        ("/countries?code=US", True),
        ("/countries?a=1;sig", False),
    ]
    for target, retained in cases:
        assert assess_links(f"<{target}>; rel=next").exact is retained


def test_each_sensitive_name_has_its_cases() -> None:
    hidden = {case["name"] for case in _CASES if case["kind"] == "hidden"}
    for form in (
        "plain",
        "part-escaped",
        "escaped",
        "escaped-lower",
        "upper",
        "twice",
        "second-of-equal",
        "empty-value",
        "after-empty-pair",
    ):
        assert {f"{form}-{name}" for name in _NAMES} <= hidden


def _plain_answer(url: str, *, hide: bool = True) -> str:
    """The rule for a query with ``&`` alone and without unprintable characters; without ``hide`` it only writes the query anew."""
    parsed = urlsplit(url)._replace(fragment="")
    if hide:
        parsed = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1])
    redacted = urlunsplit(parsed._replace(query="__elspeth_query_redacted=too_many_fields"))
    if not parsed.query:
        return urlunsplit(parsed)
    if hide and len(parsed.query) > MAX_AUDIT_QUERY_CHARS:
        return redacted
    try:
        pairs = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=MAX_AUDIT_QUERY_FIELDS if hide else None)
    except ValueError:
        return redacted
    if hide and sum(is_sensitive_query_param(name) for name, _value in pairs) > MAX_AUDIT_QUERY_FINGERPRINTS:
        return redacted
    written = [
        (name, f"<fingerprint:{secret_fingerprint(value)}>" if hide and is_sensitive_query_param(name) else value) for name, value in pairs
    ]
    return urlunsplit(parsed._replace(query=urlencode(written)))


@st.composite
def _spelled(draw: st.DrawFn, text: str) -> str:
    """The text with any of its characters escaped, in either case of the digits."""
    written = ""
    for char in text:
        form = draw(st.sampled_from(["plain", "upper", "escaped", "escaped-lower"]))
        written += {"plain": char, "upper": char.upper(), "escaped": f"%{ord(char):02X}", "escaped-lower": f"%{ord(char):02x}"}[form]
    return written


@st.composite
def _urls(draw: st.DrawFn) -> str:
    names = st.sampled_from([*_NAMES, "a", "q", "author", "cursor", ""]).flatmap(_spelled)
    values = st.one_of(st.just(_VALUE), st.sampled_from(["", "1", "x+y", "x%20y", "10:30,11", "%ff", "é", "\u202e", "\n"]))
    pairs = draw(st.lists(st.tuples(names, st.sampled_from(["=", "", "%3D", "=="]), values), max_size=5))
    query = "".join(draw(st.sampled_from(["&", "&&", ";", "&+", "&my_"])) + "".join(pair) for pair in pairs)
    user = draw(st.sampled_from(["", "", "", "@", f"user:{_VALUE}@", f"{_VALUE}@b@"]))
    fragment = draw(st.sampled_from(["", "", "#", f"#{_VALUE}", f"#token={_VALUE}"]))
    path = draw(st.sampled_from(["", "/", "/p", "/%7Euser/a%20b"]))
    return f"https://{user}a.example{path}{draw(st.sampled_from(['', '?', '?a=1']))}{query}{fragment}"


@given(url=_urls())
@settings(max_examples=1500, deadline=None)
def test_nothing_less_is_hidden_than_by_the_plain_rule(url: str) -> None:
    plain_answer = _plain_answer(url)
    found = audited_url(url)
    assert fingerprint_url(url) == found.value
    if found.value == "<redacted-http-url>":
        # A name is sensitive only with, or only without, an unprintable character. The whole address is hidden.
        assert not url.isprintable()
        plain = url.partition("#")[0]
        assert any(audited_url(form).withheld for form in ("".join(filter(str.isprintable, plain)), plain.replace("\n", "\x1f")))
        return
    if ";" in url and found.hidden and found.value != plain_answer:
        # A sensitive name after ";" is hidden too, and nothing less.
        assert found.value.count("%3Cfingerprint") > plain_answer.count("%3Cfingerprint")
        assert unquote_plus(found.value).count(_VALUE) <= unquote_plus(plain_answer).count(_VALUE)
        return
    if plain_answer != _plain_answer(url, hide=False):
        assert found.hidden
    if found.hidden:
        assert found.value == plain_answer
    else:
        assert found.value == url.partition("#")[0]


@pytest.mark.parametrize(
    ("query", "value"),
    [
        ("a=1;token=S", "a=1&token=F(S)"),
        ("a=1;b=2;token=S;c=3", "a=1%3Bb%3D2&token=F(S;c=3)"),
        ("a;b;t%6Fken=S&c=3", "a%3Bb%3Btoken=F(S)&c=3"),
        (";token=S", "%3Btoken=F(S)"),
        ("a=;my.token=S", "a=&my.token=F(S)"),
        ("a;token=S;b=2", "a%3Btoken=F(S;b=2)"),
        ("token=S;b=2", "token=F(S;b=2)"),
    ],
)
def test_a_semicolon_can_separate_fields(query: str, value: str) -> None:
    before, _, rest = value.partition("F(")
    hidden, _, after = rest.partition(")")
    expected = f"{before}%3Cfingerprint%3A{secret_fingerprint(hidden)}%3E{after}"
    assert audited_url(f"https://a.example/p?{query}") == AuditedURL(f"https://a.example/p?{expected}", withheld=True, rewritten=False)


@pytest.mark.parametrize(
    "query",
    ["a=1;b=2", "a=1;;b", ";", "a;b;c=3&d", "a=1%3Btoken%3DS", "a=1;author=S", "a=1;token", ";".join(["a=1"] * 400)],
    ids=["two", "empty", "only", "mixed", "escaped", "other-name", "no-value", "many"],
)
def test_a_semicolon_with_nothing_hidden_stays(query: str) -> None:
    url = f"https://a.example/p?{query}"
    assert audited_url(url) == AuditedURL(url, withheld=False, rewritten=False)


@given(name=st.sampled_from(_NAMES).flatmap(_spelled), before=st.sampled_from(["", "a=1&", "a=%20&&", "token=x&", "a=1;", "a;b=2;"]))
@settings(max_examples=500, deadline=None)
def test_the_value_of_a_sensitive_name_is_nowhere_in_the_answer(name: str, before: str) -> None:
    for value in (_VALUE, quote(_VALUE, safe="").replace("-", "%2d")):
        found = audited_url(f"https://a.example/p?{before}{name}={value}")
        assert found.hidden
        assert _VALUE not in unquote_plus(unquote_plus(found.value))


@given(url=_urls(), relative=st.booleans())
@settings(max_examples=1000, deadline=None)
def test_a_retained_link_has_nothing_hidden(url: str, relative: bool) -> None:
    target = url.removeprefix("https:") if relative else url
    assessment = assess_links(f"<{target}>; rel=next")
    if assessment.exact:
        assert audited_url(target) == AuditedURL(target.partition("#")[0], withheld=False, rewritten=False)
        assert assessment.audited == f"<{target.partition('#')[0]}>; rel=next"
    # An ignored parameter does not make a refused target acceptable.
    other = assess_links(f'<{target}>; rel="next x-y"; title="{_VALUE}"')
    assert other.exact is assessment.exact
    if other.exact:
        assert _VALUE not in other.audited.removeprefix(f"<{target.partition('#')[0]}>")
        assert assess_links(other.audited).evidence == other.evidence
