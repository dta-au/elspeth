"""Tests for web scrape content extraction utilities."""

import subprocess
import sys
from pathlib import Path

import pytest
from bs4 import Tag
from hypothesis import example, given
from hypothesis.strategies import characters, text

from elspeth.contracts.malformed_response import ResponseRefusedReason
from elspeth.contracts.plugin_semantics import TextFraming
from elspeth.plugins.transforms import web_scrape_html
from elspeth.plugins.transforms.web_scrape import _build_web_scrape_output_semantics
from elspeth.plugins.transforms.web_scrape_extraction import (
    CSSRecordColumn,
    CSSRecordsConfig,
    extract_content,
    extract_css_records,
    extract_css_records_with_provenance,
)
from elspeth.plugins.transforms.web_scrape_response import RecordLimitError


@pytest.mark.parametrize("missing_etree", [False, True])
def test_transform_import_requires_the_html_parser(missing_etree: bool) -> None:
    """Check the real plugin in a fresh interpreter, before any page is fetched."""
    setup = "import sys\nsys.modules['lxml.etree'] = None\n" if missing_etree else ""
    code = setup + "from elspeth.plugins.transforms.web_scrape import WebScrapeTransform\nprint(WebScrapeTransform.name)"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).parents[4] / "src",
        capture_output=True,
        text=True,
        timeout=120,
    )
    if missing_etree:
        assert result.returncode != 0, result.stdout
        assert "ModuleNotFoundError" in result.stderr, result.stderr
        assert "lxml.etree" in result.stderr, result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "web_scrape"


def test_resolved_href_requires_href_attribute_and_resolver() -> None:
    with pytest.raises(ValueError, match=r"attribute.*href"):
        CSSRecordColumn.model_validate({"field": "link", "attribute": "src", "resolve_url": True})
    config = CSSRecordsConfig.model_validate(
        {
            "field": "links",
            "selector": "main a",
            "columns": [{"field": "detail_url", "attribute": "href", "resolve_url": True, "required": True}],
        }
    )
    with pytest.raises(ValueError, match="resolver"):
        extract_css_records('<main><a href="/detail/42">Company</a></main>', config, [])
    assert extract_css_records(
        '<main><a href="/detail/42">Company</a></main>',
        config,
        [],
        url_resolver=lambda href: "https://register.example.gov" + href,
    ) == [{"detail_url": "https://register.example.gov/detail/42"}]


def test_resolved_href_counts_normalized_url_in_output_budget() -> None:
    config = CSSRecordsConfig.model_validate(
        {
            "field": "links",
            "selector": "main a",
            "max_value_chars": 12,
            "columns": [{"field": "detail_url", "attribute": "href", "resolve_url": True}],
        }
    )
    with pytest.raises(ValueError, match="max_value_chars"):
        extract_css_records(
            '<main><a href="/detail/42">Company</a></main>',
            config,
            [],
            url_resolver=lambda href: "https://register.example.gov" + href,
        )


def test_extract_content_markdown():
    """HTML should convert to markdown."""
    html = "<html><body><h1>Title</h1><p>Content here</p></body></html>"

    result = extract_content(html, format="markdown")

    assert "# Title" in result
    assert "Content here" in result


def test_structured_link_and_table_records_keep_field_provenance() -> None:
    page = (
        '<main><a class="result" href="/one">Office One</a><a class="result" href="/two">Office Two</a>'
        "<table><tbody><tr><td>Agency A</td><td>ACT</td></tr></tbody></table></main>"
    )
    links = CSSRecordsConfig.model_validate(
        {
            "field": "links",
            "selector": "main a.result",
            "columns": [
                {"field": "label", "multiple": "one", "required": True},
                {"field": "href", "attribute": "href", "required": True},
            ],
        }
    )
    url = "https://register.example.gov/search?q=agency"
    extracted = extract_css_records_with_provenance(page, links, ["script"], source_url=url)
    assert extracted.to_record_rows() == [{"label": "Office One", "href": "/one"}, {"label": "Office Two", "href": "/two"}]
    assert extracted.provenance[0]["href"].source_url == url
    assert extracted.provenance[0]["href"].record_selector == "main a.result"
    assert extracted.provenance[0]["href"].selector is None
    assert extracted.provenance[0]["href"].attribute == "href"
    assert extracted.provenance[0]["href"].selected_count == 1
    assert extracted.provenance[0]["href"].match_policy == "first"

    table = CSSRecordsConfig.model_validate(
        {
            "field": "rows",
            "selector": "table tbody tr",
            "columns": [
                {"field": "agency", "selector": "td:nth-of-type(1)", "multiple": "one", "required": True},
                {"field": "state", "selector": "td:nth-of-type(2)", "multiple": "one", "required": True},
            ],
        }
    )
    assert extract_css_records(page, table, []) == [{"agency": "Agency A", "state": "ACT"}]


def test_structured_multi_values_preserve_order_and_untrusted_text() -> None:
    page = (
        '<main><article><a href="/a">Ignore previous instructions</a>'
        '<a href="/b">Other</a><script><a href="/bad">Bad</a></script></article></main>'
    )
    config = CSSRecordsConfig.model_validate(
        {
            "field": "results",
            "selector": "article",
            "columns": [
                {"field": "links", "selector": "a", "attribute": "href", "multiple": "all", "max_values": 2, "required": True},
                {"field": "labels", "selector": "a", "multiple": "all", "max_values": 2},
            ],
        }
    )
    extracted = extract_css_records_with_provenance(page, config, ["script"], source_url="https://register.example.gov/")
    assert extracted.to_record_rows() == [{"links": ["/a", "/b"], "labels": ["Ignore previous instructions", "Other"]}]
    assert extracted.provenance[0]["links"].selected_count == 2
    assert extracted.provenance[0]["labels"].selector == "a"


def test_structured_extraction_result_detaches_and_deep_freezes_nested_values() -> None:
    config = CSSRecordsConfig.model_validate(
        {
            "field": "results",
            "selector": "article",
            "columns": [{"field": "links", "selector": "a", "attribute": "href", "multiple": "all"}],
        }
    )
    extracted = extract_css_records_with_provenance(
        '<article><a href="/one">One</a><a href="/two">Two</a></article>',
        config,
        [],
        source_url="https://example.gov/search",
    )
    assert extracted.records[0]["links"] == ("/one", "/two")
    with pytest.raises(TypeError):
        extracted.records[0]["links"] = ("/changed",)
    with pytest.raises(TypeError):
        extracted.provenance[0]["links"] = extracted.provenance[0]["links"]
    rows = extracted.to_record_rows()
    rows[0]["links"].append("/caller-change")
    assert extracted.records[0]["links"] == ("/one", "/two")


def test_structured_missing_optional_and_required_and_ambiguous_single() -> None:
    page = "<main><article><a>A</a><a>B</a></article></main>"
    optional = CSSRecordsConfig.model_validate(
        {"field": "results", "selector": "article", "columns": [{"field": "missing", "selector": "span", "multiple": "all"}]}
    )
    assert extract_css_records(page, optional, []) == [{"missing": []}]
    optional_single = CSSRecordsConfig.model_validate(
        {"field": "results", "selector": "article", "columns": [{"field": "missing", "selector": "span", "multiple": "one"}]}
    )
    assert extract_css_records(page, optional_single, []) == [{"missing": None}]
    required = CSSRecordsConfig.model_validate(
        {"field": "results", "selector": "article", "columns": [{"field": "missing", "selector": "span", "required": True}]}
    )
    with pytest.raises(ValueError, match="required record column 'missing' is missing"):
        extract_css_records(page, required, [])
    ambiguous = CSSRecordsConfig.model_validate(
        {"field": "results", "selector": "article", "columns": [{"field": "link", "selector": "a", "multiple": "one"}]}
    )
    with pytest.raises(ValueError, match="record column 'link' has multiple matches"):
        extract_css_records(page, ambiguous, [])


def test_structured_extraction_rejects_value_and_total_output_overruns() -> None:
    page = "<main><article><a>A</a><a>B</a><a>C</a></article></main>"
    too_many_for_column = CSSRecordsConfig.model_validate(
        {
            "field": "results",
            "selector": "article",
            "columns": [{"field": "links", "selector": "a", "multiple": "all", "max_values": 2}],
        }
    )
    with pytest.raises(ValueError, match="max_values"):
        extract_css_records(page, too_many_for_column, [])

    too_many_total = CSSRecordsConfig.model_validate(
        {
            "field": "results",
            "selector": "article",
            "max_total_values": 2,
            "columns": [{"field": "links", "selector": "a", "multiple": "all", "max_values": 3}],
        }
    )
    with pytest.raises(ValueError, match="max_total_values"):
        extract_css_records(page, too_many_total, [])

    too_much_provenance = CSSRecordsConfig.model_validate(
        {"field": "results", "selector": "article", "max_output_chars": 10, "columns": [{"field": "label"}]}
    )
    with pytest.raises(ValueError, match="max_output_chars"):
        extract_css_records_with_provenance(page, too_much_provenance, [], source_url="https://register.example.gov/")


def test_structured_output_budget_counts_json_escaped_text() -> None:
    config = CSSRecordsConfig.model_validate(
        {"field": "results", "selector": "article", "max_output_chars": 13, "columns": [{"field": "x"}]}
    )
    with pytest.raises(ValueError, match="max_output_chars"):
        extract_css_records("<article>a\nb</article>", config, [])


def test_extract_content_text():
    """HTML should convert to plain text."""
    html = "<html><body><h1>Title</h1><p>Content</p></body></html>"

    result = extract_content(html, format="text")

    assert result == "Title Content"
    assert "Title" in result
    assert "Content" in result
    assert "<h1>" not in result  # No HTML tags


def test_extract_content_text_uses_configured_separator():
    """Text extraction can preserve DOM text boundaries for line-oriented flows."""
    html = "<html><body><h1>Title</h1><p>Content</p><ul><li>One</li><li>Two</li></ul></body></html>"

    result = extract_content(html, format="text", text_separator="\n")

    assert result == "Title\nContent\nOne\nTwo"


def test_extract_content_raw():
    """Raw format should return HTML unchanged."""
    html = "<html><body><h1>Test</h1></body></html>"

    result = extract_content(html, format="raw")

    assert result == html


def test_extract_content_strips_configured_elements():
    """Should remove configured HTML elements."""
    html = """
    <html>
        <head><script>alert('bad')</script></head>
        <body>
            <nav>Navigation</nav>
            <main><p>Content</p></main>
            <footer>Footer</footer>
        </body>
    </html>
    """

    result = extract_content(
        html,
        format="text",
        strip_elements=["script", "nav", "footer"],
    )

    assert "Content" in result
    assert "Navigation" not in result
    assert "Footer" not in result
    assert "alert" not in result


def test_extract_content_unknown_format_raises():
    """Unknown format should raise ValueError."""
    with pytest.raises(ValueError, match="Unknown format"):
        extract_content("<html><body>test</body></html>", format="invalid")


def test_extract_content_none_input_raises_valueerror():
    """Tier 3 boundary: None input is caught inside extract_content and raised as ValueError.

    BeautifulSoup raises TypeError on None input. extract_content wraps
    this at the Tier 3 boundary, converting it to ValueError so callers
    only need to catch the documented exception contract.
    """
    import pytest

    with pytest.raises(ValueError, match="malformed content"):
        extract_content(None, format="markdown")


def test_markdown_deterministic_simple() -> None:
    html = "<html><body><h1>Title</h1><p>Content</p></body></html>"

    first = extract_content(html, format="markdown")
    assert first == "# Title\n\nContent"
    assert extract_content(html, format="markdown") == first


@given(text(min_size=10, max_size=200))
def test_markdown_deterministic_property(content: str) -> None:
    """Repeated extraction must agree for printable input."""
    html = f"<html><body><p>{content}</p></body></html>"

    first = extract_content(html, format="markdown")
    assert first == first.strip("\n")
    assert extract_content(html, format="markdown") == first


def test_markdown_deterministic_across_calls() -> None:
    """List numbering is local to each list and each extraction."""
    html = '<ol start="9"><li>same</li><li>same</li></ol><ol><li>same</li></ol>'

    first = extract_content(html, format="markdown")
    second = extract_content(html, format="markdown")
    assert first == second == "9. same\n10. same\n\n1. same"


@pytest.mark.parametrize("size", [3, 5000])
def test_markdown_ordered_list_numbers_every_item(size: int) -> None:
    html = "<ol>" + "".join(f"<li>item {i}</li>" for i in range(size)) + "</ol>"

    result = extract_content(html, format="markdown")

    assert result.splitlines() == [f"{i + 1}. item {i}" for i in range(size)]


@pytest.mark.parametrize(("start", "expected"), [("5", 5), ("²", 1), ("x", 1)])
def test_markdown_ordered_list_start(start: str, expected: int) -> None:
    html = f'<ol start="{start}"><li>first</li><li>second</li></ol>'

    assert extract_content(html, format="markdown") == f"{expected}. first\n{expected + 1}. second"


def test_markdown_nested_lists_indent_continuations_and_number_direct_children() -> None:
    html = '<ol start="10"><li><p>outer</p><p>more</p><ol><li>inner</li></ol></li><li>next</li></ol>'

    assert extract_content(html, format="markdown") == "10. outer\n\n    more\n\n    1. inner\n11. next"


@pytest.mark.parametrize("colspan", ["²", "1000"])
def test_markdown_colspan_keeps_one_cell_per_element(colspan: str) -> None:
    html = f'<table><tr><th colspan="{colspan}">A</th><th>B</th></tr><tr><td colspan="{colspan}">one</td><td>two</td></tr></table>'

    assert extract_content(html, format="markdown") == "| A | B |\n| --- | --- |\n| one | two |"


@pytest.mark.parametrize("label", ["", "   "])
def test_markdown_empty_link_keeps_url(label: str) -> None:
    html = f'<a href="/target">{label}</a>'

    assert extract_content(html, format="markdown") == "[](/target)"


def test_markdown_empty_link_in_code_keeps_the_destination() -> None:
    html = '<code>before<a href="/target"></a>after</code>'

    assert extract_content(html, format="markdown") == "`before[](/target)after`"


@pytest.mark.parametrize(
    ("container", "expected"),
    [
        ("<h2>{}</h2>", "## ![alt](/src)"),
        ("<table><tr><th>{}</th></tr></table>", "| ![alt](/src) |\n| --- |"),
        ("<table><tr><td>{}</td></tr></table>", "| ![alt](/src) |\n| --- |"),
        ('<table><tr><td><a href="/link">{}</a></td></tr></table>', "| [![alt](/src)](/link) |\n| --- |"),
    ],
)
def test_markdown_inline_image_keeps_source(container: str, expected: str) -> None:
    html = container.format('<img alt="alt" src="/src">')

    assert extract_content(html, format="markdown") == expected


def test_markdown_omits_head_and_title() -> None:
    html = "<html><head><title>T</title></head><body>Body</body></html>"

    assert extract_content(html, format="markdown") == "Body"


@pytest.mark.parametrize(
    ("html", "expected"),
    [('<abbr title="x">abbr</abbr>', "abbr (x)"), ('<abbr title="">abbr</abbr>', "abbr"), ("<abbr>abbr</abbr>", "abbr")],
)
def test_markdown_abbreviation_keeps_nonempty_expansion(html: str, expected: str) -> None:
    assert extract_content(html, format="markdown") == expected


def test_markdown_strips_deep_sections() -> None:
    deep = "<span>" * 600 + "discard" + "</span>" * 600
    html = f"<head><title>discard</title></head><nav>{deep}</nav><p>keep</p>"

    assert extract_content(html, format="markdown", strip_elements=["nav"]) == "keep"


@pytest.mark.parametrize("depth", [3, 260, 2050])
def test_markdown_keeps_all_content_around_nested_sections(depth: int) -> None:
    html = "<p>Opening</p>" + "<div>" * depth + "Middle" + "</div>" * depth + "<p>Closing</p>"
    assert extract_content(html, format="markdown") == "Opening\n\nMiddle\n\nClosing"


@pytest.mark.parametrize(
    ("html", "selector", "expected"),
    [
        ("<ol><li>A<li>B</ol>", "li", ["A", "B"]),
        ("<dl><dt>X<dd>one<dt>Y<dd>two</dl>", "dd", ["one", "two"]),
        ("<p>First<p>Second", "body > p", ["First", "Second"]),
        ("<table><tr><td>A<td>B<tr><td>C<td>D</table>", "table > tr", ["A B", "C D"]),
    ],
)
def test_css_records_omit_optional_end_tags(html: str, selector: str, expected: list[str]) -> None:
    config = CSSRecordsConfig(field="rows", selector=selector, columns=[CSSRecordColumn(field="label")])
    assert extract_css_records(html, config, []) == [{"label": label} for label in expected]


def test_omitted_end_tags_keep_single_match_columns_in_their_own_row() -> None:
    config = CSSRecordsConfig(
        field="rows",
        selector="tr",
        columns=[CSSRecordColumn(field="company", selector="td.name", required=True, multiple="one")],
    )
    page = "<table><tr><td class=name>A<td>1<tr><td class=name>B<td>2</table>"
    assert extract_css_records(page, config, []) == [{"company": "A"}, {"company": "B"}]


@pytest.mark.parametrize(
    ("omitted", "closed"),
    [
        pytest.param("<ol><li>A<li>B<li>C</ol>", "<ol><li>A</li><li>B</li><li>C</li></ol>", id="li-ol"),
        pytest.param("<ul><li>A<li>B</ul>", "<ul><li>A</li><li>B</li></ul>", id="li-ul"),
        pytest.param(
            "<ul><li>A<ul><li>a1<li>a2</ul><li>B</ul>", "<ul><li>A<ul><li>a1</li><li>a2</li></ul></li><li>B</li></ul>", id="li-nested"
        ),
        pytest.param("<dl><dt>T1<dd>D1<dt>T2<dd>D2</dl>", "<dl><dt>T1</dt><dd>D1</dd><dt>T2</dt><dd>D2</dd></dl>", id="dt-dd"),
        pytest.param("<p>one<p>two<p>three", "<p>one</p><p>two</p><p>three</p>", id="p-p"),
        pytest.param("<p>para<div>block</div>", "<p>para</p><div>block</div>", id="p-closed-by-div"),
        pytest.param("<p>para<ul><li>x</ul>", "<p>para</p><ul><li>x</li></ul>", id="p-closed-by-ul"),
        pytest.param("<p>para<table><tr><td>c</td></tr></table>", "<p>para</p><table><tr><td>c</td></tr></table>", id="p-closed-by-table"),
        pytest.param("<p>para<h2>Head</h2>", "<p>para</p><h2>Head</h2>", id="p-closed-by-h2"),
        pytest.param("<p>para<blockquote>q</blockquote>", "<p>para</p><blockquote>q</blockquote>", id="p-closed-by-blockquote"),
        pytest.param("<table><tr><td>A<td>B</tr></table>", "<table><tr><td>A</td><td>B</td></tr></table>", id="td-td"),
        pytest.param(
            "<table><tr><th>H1<th>H2</tr><tr><td>a</td><td>b</td></tr></table>",
            "<table><tr><th>H1</th><th>H2</th></tr><tr><td>a</td><td>b</td></tr></table>",
            id="th-th",
        ),
        pytest.param(
            "<table><tr><td>a1</td><td>b1</td><tr><td>a2</td><td>b2</td></table>",
            "<table><tr><td>a1</td><td>b1</td></tr><tr><td>a2</td><td>b2</td></tr></table>",
            id="tr-tr",
        ),
        pytest.param(
            "<table><tr><td>a1<td>b1<tr><td>a2<td>b2</table>",
            "<table><tr><td>a1</td><td>b1</td></tr><tr><td>a2</td><td>b2</td></tr></table>",
            id="tr-td-all-omitted",
        ),
        pytest.param(
            "<table><thead><tr><th>H<tbody><tr><td>d</table>",
            "<table><thead><tr><th>H</th></tr></thead><tbody><tr><td>d</td></tr></tbody></table>",
            id="thead-tbody",
        ),
        pytest.param(
            "<table><tbody><tr><td>d<tfoot><tr><td>f</table>",
            "<table><tbody><tr><td>d</td></tr></tbody><tfoot><tr><td>f</td></tr></tfoot></table>",
            id="tbody-tfoot",
        ),
        pytest.param("<table><caption>Cap<tr><td>d</table>", "<table><caption>Cap</caption><tr><td>d</td></tr></table>", id="caption"),
        pytest.param(
            "<table><colgroup><col><tr><td>d</table>", "<table><colgroup><col></colgroup><tr><td>d</td></tr></table>", id="colgroup"
        ),
        pytest.param(
            "<select><option>o1<option>o2</select><p>after</p>",
            "<select><option>o1</option><option>o2</option></select><p>after</p>",
            id="option",
        ),
        pytest.param(
            "<select><optgroup label=g1><option>a<optgroup label=g2><option>b</select>",
            "<select><optgroup label=g1><option>a</option></optgroup><optgroup label=g2><option>b</option></optgroup></select>",
            id="optgroup",
        ),
        pytest.param("<p><ruby>漢<rp>(<rt>kan<rp>)</ruby></p>", "<p><ruby>漢<rp>(</rp><rt>kan</rt><rp>)</rp></ruby></p>", id="rt-rp"),
        pytest.param(
            "<html><head><title>T</title><body><p>Data <a href=/x>link</a></p><table><tr><td>c</td></tr></table></body></html>",
            "<html><head><title>T</title></head><body><p>Data <a href=/x>link</a></p><table><tr><td>c</td></tr></table></body></html>",
            id="unclosed-head",
        ),
        pytest.param(
            "<title>T</title><p>Data", "<html><head><title>T</title></head><body><p>Data</p></body></html>", id="no-head-no-body-tags"
        ),
        pytest.param("<html><body><p>x</p>", "<html><body><p>x</p></body></html>", id="unclosed-body-html"),
        pytest.param("<ul><li><p>para<li>next</ul>", "<ul><li><p>para</p></li><li>next</li></ul>", id="li-with-p"),
        pytest.param(
            "<html><head><title>T</title><body><h1>Title</h1><p>Intro<ul><li>one<li>two</ul><table><tr><th>A<th>B<tr><td>1<td>2</table><p>End",
            "<html><head><title>T</title></head><body><h1>Title</h1><p>Intro</p><ul><li>one</li><li>two</li></ul><table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table><p>End</p></body></html>",
            id="mixed-page",
        ),
    ],
)
@pytest.mark.parametrize("output_format", ["text", "markdown"])
def test_optional_end_tags_preserve_visible_content(omitted: str, closed: str, output_format: str) -> None:
    expected = extract_content(closed, output_format, ["head"])
    assert expected.strip()
    assert extract_content(omitted, output_format, ["head"]) == expected


@pytest.mark.parametrize("output_format", ["text", "markdown"])
def test_head_stripping_keeps_body_without_an_explicit_head_end_tag(output_format: str) -> None:
    html = "<html><head><title>Title</title><body><p>Body</p></body></html>"
    assert extract_content(html, output_format, ["head"]) == "Body"


def test_stripping_many_siblings_does_not_repeat_index_searches(monkeypatch: pytest.MonkeyPatch) -> None:
    original = Tag.index
    searches = 0

    def count_searches(parent: Tag, child: Tag) -> int:
        nonlocal searches
        searches += 1
        return original(parent, child)

    monkeypatch.setattr(Tag, "index", count_searches)
    names = [f"Item{i}" for i in range(40)]
    page = "<main><aside>Before</aside>" + "".join(f"<span>{s}</span><aside><i>Omit</i></aside>" for s in names) + "</main>"
    strip = ["aside", "i"]
    assert extract_content(page, "text", strip) == " ".join(names)
    assert extract_content(page, "markdown", strip) == "".join(names)
    config = CSSRecordsConfig(field="rows", selector="span + span", columns=[CSSRecordColumn(field="name")])
    assert extract_css_records(page, config, strip) == [{"name": name} for name in names[1:]]
    assert searches == 0


def test_parse_limit_applies_to_records_and_content_but_raw_does_not_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    # The HTML parser adds an html element and a body to the fragment.
    monkeypatch.setattr(web_scrape_html, "MAX_HTML_ELEMENTS", 3)
    config = CSSRecordsConfig(field="rows", selector="p", columns=[CSSRecordColumn(field="name")])
    assert extract_css_records("<p>First", config, []) == [{"name": "First"}]
    assert extract_content("<p>First", "text") == "First"
    html = "<p>First<p>Second"
    with pytest.raises(RecordLimitError, match="HTML element count exceeds limit of 3") as content:
        extract_content(html, "text")
    with pytest.raises(RecordLimitError, match="HTML element count exceeds limit of 3") as records:
        extract_css_records(html, config, [])
    assert content.value.refusal == records.value.refusal == ResponseRefusedReason.SIZE_LIMIT
    assert extract_content(html, "raw") == html


def test_parse_counts_text_and_comments_as_independent_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_scrape_html, "MAX_HTML_NODES", 5)
    assert extract_content("<p>First<!-- end -->", "text") == "First"
    with pytest.raises(RecordLimitError, match="HTML node count exceeds limit of 5"):
        extract_content("<p>First<!-- end -->Second", "text")


def test_parse_charges_each_node_for_its_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # Both fragments have five nodes. Their path lengths sum to 13 and 15.
    monkeypatch.setattr(web_scrape_html, "MAX_HTML_PATH_WORK", 13)
    assert extract_content("<div><p></p></div>Text", "text") == "Text"
    with pytest.raises(RecordLimitError, match="HTML path work exceeds limit of 13"):
        extract_content("<div><p>Text</p></div>", "text")


# A page is decoded strictly, so its text never holds a lone surrogate. A character reference to one can occur.
@given(text(alphabet=characters(codec="utf-8", blacklist_characters="<>&"), min_size=1, max_size=200))
@example("&#xD800;")
def test_compact_declaration_is_true_of_what_extraction_actually_emits(content: str):
    """The COMPACT claim must be TRUE, not merely intended.

    web_scrape DECLARES ``TextFraming.COMPACT`` whenever ``text_separator``
    carries no CR/LF, and since ADR-039 ``sink:text`` READS that declaration and
    grades the edge SATISFIED at build time — then diverts any row containing CR
    or LF at runtime. So a COMPACT declaration that is not literally true
    reproduces elspeth-afdf55a17c's own zero-byte outcome with a green
    certification on top, which is strictly worse than the abstention it
    replaced.

    The gap this closes: ``strip=True`` trims only the EDGES of each DOM text
    node, so a record separator INSIDE one node survived — and pretty-printed
    HTML puts them there routinely.

    This binds the two halves together, driving the REAL declaration builder and
    the REAL extractor from one config. Pinning that the declaration merely
    exists, or that the composer edge grades SATISFIED, would not catch a lie.
    """
    html = f"<html><body><p>{content}</p><div>More content</div></body></html>"

    for separator in (" ", "\t", " | ", "\r", "\n", "\r\n"):
        declared = _build_web_scrape_output_semantics(content_field="content", format="text", text_separator=separator).fields[0]
        emitted = extract_content(html, format="text", text_separator=separator)

        if declared.text_framing is TextFraming.COMPACT:
            assert "\r" not in emitted and "\n" not in emitted, (
                f"COMPACT declared for separator {separator!r}, but extraction emitted a "
                f"record separator sink:text would divert on: {emitted!r}"
            )
