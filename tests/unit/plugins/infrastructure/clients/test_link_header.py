"""Link recipient grammar and evidence spans."""

import pytest

from elspeth.plugins.infrastructure.clients.link_header import LINK_PARSE_CAP, LinkGrammarError, LinkParseLimit, parse_link_header


def test_relation_list_and_first_rel() -> None:
    (item,) = parse_link_header('</n>; REL="next  version-history https://example.org/r"; rel=ignored').values
    assert [rel.name for rel in item.relations] == ["next", "version-history", "https://example.org/r"]
    extension = item.relations[-1].extension
    assert extension is not None and extension.host == "example.org"


@pytest.mark.parametrize("param", ["anchor", "rev", "type", "title", "title*", "hreflang", "media"])
def test_opaque_parameter(param: str) -> None:
    (item,) = parse_link_header(rf'</n>; rel=next; {param}="a, b;\"c"').values
    assert item.params[-1].name == param
    assert item.params[-1].value == 'a, b;"c'


def test_tokens_and_empty_slots() -> None:
    raw = ",,</n>; rel=next; flag; a*=x+y,, </p>; rel=prev, "
    first, second = parse_link_header(raw).values
    assert first.params[1].value is None
    assert first.params[2].value == "x+y"
    assert raw[slice(*second.span)] == second.raw == "</p>; rel=prev"


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("</n>; rel=1next", id="relation"),
        pytest.param("</n>; rel=next; x=a/b", id="token"),
        pytest.param('</n>; rel=next; x="unfinished', id="quote"),
        pytest.param("</n>; rel=next </p>; rel=prev", id="separator"),
        pytest.param("</n>; rel=next\r", id="control"),
        pytest.param("</n>", id="missing-rel"),
        pytest.param("</n%>; rel=next", id="uri"),
    ],
)
def test_invalid_link(raw: str) -> None:
    with pytest.raises(LinkGrammarError):
        parse_link_header(raw)


def test_parse_limit() -> None:
    assert parse_link_header("," * LINK_PARSE_CAP).values == ()
    with pytest.raises(LinkParseLimit):
        parse_link_header("," * (LINK_PARSE_CAP + 1))
