"""HTML formatting, content retention and Markdown work limits."""

from random import Random

import markdownify
import pytest
from bs4 import Tag

from elspeth.contracts.malformed_response import ResponseRefusedReason
from elspeth.plugins.transforms import web_scrape_markdown
from elspeth.plugins.transforms.web_scrape_extraction import extract_content
from elspeth.plugins.transforms.web_scrape_html import parse_html
from elspeth.plugins.transforms.web_scrape_response import RecordLimitError


@pytest.mark.parametrize(
    ("container", "destination", "label"),
    [
        ("code", "mailto:first@example.com", "first@example.com"),
        ("pre", "mailto:second@example.com", "second@example.com"),
        ("code", "https://example.com/pattern#constructs", "with"),
        ("code", "https://example.com/printf", "printf"),
        ("code", "/docs/table_role", "table"),
        ("kbd", "#example", "tab"),
        ("samp", "?page=2", "sample"),
    ],
)
def test_links_remain_literal_inside_code(container: str, destination: str, label: str) -> None:
    html = f'<{container}>hit <a href="{destination}">{label}</a> here</{container}>'
    expected = f"hit [{label}]({destination}) here"
    assert extract_content(html, "markdown") == (f"```\n{expected}\n```" if container == "pre" else f"`{expected}`")


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ('<a href="/docs">/docs</a>', "[/docs](/docs)"),
        ('<p>Visit<a href="/docs"> /docs </a>now</p>', "Visit [/docs](/docs) now"),
        ('<a href="https://example.org/">https://example.org/</a>', "<https://example.org/>"),
        ('<p>See<a href="https://example.org/"> https://example.org/ </a>now</p>', "See <https://example.org/> now"),
        ('<p>See<a href="/a">&nbsp;/a&nbsp;</a>now</p>', "See\xa0[/a](/a)\xa0now"),
        ('<p>Read<a name="intro"> the introduction </a>first.</p>', "Read the introduction first."),
        ('<a href="/docs" title="A &quot;quoted&quot; title"></a>', r'[](/docs "A \"quoted\" title")'),
        ("<soup>Soup</soup>", "Soup"),
        ('<video poster="/poster"><source src="/movie"><source src="/other">Clip</video>', "[![Clip](/poster)](/movie)"),
        ("<table><tr><td>A<table><tr><td>B</td></tr></table></td></tr></table>", "| A  | B | | --- | |\n| --- | --- |"),
        ("<p>literal_a*b&nbsp;with\u2028lines\u0085kept</p>", "literal_a*b\xa0with\u2028lines\u0085kept"),
        ("<code>crt<i>mcu</i>-cvt.o</code>", "`crtmcu-cvt.o`"),
        ("<pre>a<span> \n\n\nb</span>\n c</pre>", "```\na \n\n\nb\n c\n```"),
        ("<pre>`x` + ``</pre>", "```\n`x` + ``\n```"),
        ("<pre>Outer<pre>Inner</pre> End</pre>", "````\nOuter\n\n```\nInner\n```\n\nEnd\n````"),
        ("<p>Before</p><script>ignored</script><style>ignored</style><p>After</p>", "Before\n\nAfter"),
        ('<meta charset="iso-8859-1"><p>café 🇦🇺 漢字</p>', "café 🇦🇺 漢字"),
    ],
)
def test_markdown_retains_content(html: str, expected: str) -> None:
    assert extract_content(html, "markdown") == expected


@pytest.mark.parametrize("example_width", [3, 6])
def test_preformatted_example_keeps_the_next_paragraph_outside_the_fence(example_width: int) -> None:
    inner = "`" * example_width
    outer = "`" * (example_width + 1)
    example = f"{inner}python\nprint(42)\n{inner}"
    html = f'<pre><code>\n{example}\n</code></pre><p>See <a href="/docs">reference</a>.</p>'
    assert extract_content(html, "markdown") == f"{outer}\n{example}\n{outer}\n\nSee [reference](/docs)."


@pytest.mark.parametrize("size", [1, 250])
def test_thread_keeps_the_outer_and_innermost_replies(size: int) -> None:
    html = "".join(f"<blockquote><div>Reply{i}" for i in range(size)) + " End" + "</div></blockquote>" * size
    result = extract_content(html, "markdown")
    assert result.count("Reply") == size
    assert result.startswith("> Reply0")
    assert result.endswith(f"Reply{size - 1} End")


def test_conversion_charges_the_text_each_ancestor_renders(monkeypatch: pytest.MonkeyPatch) -> None:
    # One character passes through its span, body, html and document.
    monkeypatch.setattr(web_scrape_markdown, "MAX_MARKDOWN_WORK", 5)
    assert extract_content("<span>x</span>", "markdown") == "x"
    nested = "<span><span>x</span></span>"
    with pytest.raises(RecordLimitError, match="Markdown conversion exceeds work limit of 5 characters") as error:
        extract_content(nested, "markdown")
    assert error.value.refusal == ResponseRefusedReason.SIZE_LIMIT
    assert extract_content(nested, "text") == "x"


def test_work_excludes_stripped_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_scrape_markdown, "MAX_MARKDOWN_WORK", 5)
    html = "<title>Metadata</title><nav>Navigation</nav><span>x</span>"
    assert extract_content(html, "markdown", strip_elements=["nav"]) == "x"


def test_markdown_size_applies_to_combined_and_generated_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_scrape_markdown, "MAX_MARKDOWN_CHARS", 6)
    assert extract_content("<span>abc</span>def", "markdown") == "abcdef"
    for html in ("<span>abc</span>defg", '<ol start="1000"><li>x</li></ol>', '<a href="/docs">x</a>'):
        with pytest.raises(RecordLimitError, match="Markdown conversion exceeds size limit of 6 characters") as error:
            extract_content(html, "markdown")
        assert error.value.refusal == ResponseRefusedReason.SIZE_LIMIT


def test_size_limit_is_applied_before_converting_the_rest_of_a_large_section(monkeypatch: pytest.MonkeyPatch) -> None:
    # The following nested section would independently exceed the work limit.
    monkeypatch.setattr(web_scrape_markdown, "MAX_MARKDOWN_CHARS", 6)
    monkeypatch.setattr(web_scrape_markdown, "MAX_MARKDOWN_WORK", 20)
    html = "<span>abc</span>defg<span><span>later</span></span>"
    with pytest.raises(RecordLimitError, match="Markdown conversion exceeds size limit of 6 characters"):
        extract_content(html, "markdown")


def test_ordered_list_counts_direct_children_without_rescanning(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_walk(*args: object, **kwargs: object) -> None:
        pytest.fail("Markdown conversion repeated a sibling or ancestor search")

    monkeypatch.setattr(Tag, "find_previous_siblings", unexpected_walk)
    monkeypatch.setattr(Tag, "find_parent", unexpected_walk)
    html = '<ol start="7"><li>A<li><li>C<ul><li>a<li>b</ul><li>D</ol>'
    assert extract_content(html, "markdown") == "7. A\n9. C\n   * a\n   * b\n10. D"


def test_numbering_is_local_when_reusing_a_converter() -> None:
    converter = web_scrape_markdown.MarkdownConverter()
    for start in (9, 2, 1):
        page = parse_html(f'<ol start="{start}"><li>same<li>same</ol>')
        assert converter.convert_soup(page) == f"{start}. same\n{start + 1}. same"


def test_nested_list_walk_grows_with_the_number_of_elements(monkeypatch: pytest.MonkeyPatch) -> None:
    """Count links traversed instead of timing conversion on a shared host."""
    pages = [parse_html("<ul><li>Item" * n + "</li></ul>" * n) for n in (32, 64)]
    read = Tag.__getattribute__
    visits = 0

    def count_links(tag: Tag, key: str) -> object:
        nonlocal visits
        if key in {"children", "parent"}:
            visits += 1
        return read(tag, key)

    monkeypatch.setattr(Tag, "__getattribute__", count_links)
    counts = []
    for n, page in zip((32, 64), pages, strict=True):
        visits = 0
        result = web_scrape_markdown.MarkdownConverter().convert_soup(page)
        assert result.count("Item") == n
        counts.append(visits)
    assert 0 < counts[0] < counts[1] <= 2 * counts[0]


def test_repeated_table_sections_do_not_rescan_their_descendants(monkeypatch: pytest.MonkeyPatch) -> None:
    html = "<table><thead><tr><td>A</td></tr><tr><td>B</td></tr></thead>" + "<tbody><tr><td>C</td></tr></tbody>" * 50 + "</table>"
    original = Tag.find_all

    def checked_find_all(self: Tag, *args: object, **kwargs: object) -> object:
        assert self.name not in {"table", "thead", "tbody", "tr"}
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Tag, "find_all", checked_find_all)
    assert extract_content(html, "markdown") == "| A |\n| --- |\n| B |" + "\n| C |" * 50


def test_iterative_walk_matches_reference_for_nested_markup() -> None:
    """Compare against the pinned library for tags with the same rendering contract."""
    reference = markdownify.MarkdownConverter(
        heading_style=markdownify.ATX,
        bullets="*",
        escape_asterisks=False,
        escape_underscores=False,
        table_infer_header=True,
        wrap=True,
        wrap_width=None,
    )
    random = Random(821)
    tags = [
        "p",
        "div",
        "article",
        "h1",
        "em",
        "strong",
        "code",
        "li",
        "ul",
        "ol",
        "blockquote",
        "dd",
        "dl",
        "hr",
        "br",
        "table",
        "tbody",
        "thead",
        "tr",
        "th",
        "td",
    ]
    text = ["a", "A B", "\n\n", " ", "漢", "<!--note-->", "x\n y", "end"]
    for index in range(100):
        names = random.choices(tags, k=14)
        # The reference uses fixed fences, so compare only single pre blocks.
        if index % 2:
            names[random.randrange(len(names))] = "pre"
        page = "".join(f"<{name}>" + random.choice(text) for name in names)
        page += "".join(f"</{name}>" + random.choice(text) for name in reversed(names))
        expected = reference.convert_soup(parse_html(page))
        assert extract_content(page, "markdown") == expected, page
