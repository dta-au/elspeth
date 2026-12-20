"""Shared HTML tree construction for page content, CSS records and pagination."""

from bs4 import BeautifulSoup, Tag
from bs4.builder._lxml import LXMLTreeBuilder
from bs4.element import PageElement
from bs4.exceptions import ParserRejectedMarkup

from elspeth.contracts.malformed_response import ResponseRefusedReason
from elspeth.plugins.transforms.web_scrape_response import RecordLimitError

# Allow a 25 MB page of short paragraphs or list items with inline markup.
# Count text, comments and the length of each node's path separately so the
# budget reflects both the size of the tree and work on its ancestor paths.
MAX_HTML_ELEMENTS = 1_500_000
MAX_HTML_NODES = 4_000_000
MAX_HTML_PATH_WORK = 64_000_000


def _limit(metric: str, limit: int) -> RecordLimitError:
    return RecordLimitError(f"HTML {metric} exceeds limit of {limit}. Request a smaller page.", refusal=ResponseRefusedReason.SIZE_LIMIT)


class _Page(BeautifulSoup):
    """Count nodes as bs4 attaches them, before selection or element removal."""

    def reset(self) -> None:
        self._elements = 0
        self._nodes = 0
        self._path_work = 0
        super().reset()

    def _count_node(self) -> None:
        self._nodes += 1
        if self._nodes > MAX_HTML_NODES:
            raise _limit("node count", MAX_HTML_NODES)
        # tagStack includes the document. Its length is the new node's depth.
        self._path_work += len(self.tagStack)
        if self._path_work > MAX_HTML_PATH_WORK:
            raise _limit("path work", MAX_HTML_PATH_WORK)

    def pushTag(self, tag: Tag) -> None:
        if tag is not self:
            self._elements += 1
            if self._elements > MAX_HTML_ELEMENTS:
                raise _limit("element count", MAX_HTML_ELEMENTS)
            self._count_node()
        super().pushTag(tag)

    def object_was_parsed(self, o: PageElement, parent: Tag | None = None, most_recent_element: PageElement | None = None) -> None:
        # lxml supplies strings (including comments and doctypes) on this path.
        self._count_node()
        super().object_was_parsed(o, parent, most_recent_element)


def _strip(soup: BeautifulSoup, excluded: set[str]) -> None:
    # Each affected parent's children pass through once. Extract at the end
    # of the list so bs4 reconnects the tree without a sibling search or shift.
    parents = {
        id(tag.parent): tag.parent for tag in soup.descendants if isinstance(tag, Tag) and tag.name in excluded and tag.parent is not None
    }
    for parent in parents.values():
        children = parent.contents
        parent.contents = []
        for child in children:
            parent.contents.append(child)
            if isinstance(child, Tag) and child.name in excluded:
                child.extract(_self_index=-1)


def parse_html(html: str, strip_elements: list[str] | None = None) -> BeautifulSoup:
    """Recover omitted HTML end tags and keep long attributes and comments intact."""
    try:
        # A missing core parser must fail plugin import, before fetching a page.
        soup = _Page(html, builder=LXMLTreeBuilder, huge_tree=True)
        if strip_elements:
            _strip(soup, set(strip_elements))
        return soup
    except (ParserRejectedMarkup, SyntaxError, AttributeError, TypeError, OverflowError) as exc:
        raise ValueError("HTML parsing failed on malformed content") from exc
