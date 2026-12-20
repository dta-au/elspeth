"""Iterative Markdown rendering of a parsed HTML page."""

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Protocol, cast

import markdownify
from bs4 import BeautifulSoup, Comment, Doctype, Tag
from bs4.element import NavigableString, PageElement

from elspeth.contracts.malformed_response import ResponseRefusedReason
from elspeth.plugins.transforms.web_scrape_response import RecordLimitError

# Count a rendered fragment once for each level that processes it. A large
# shallow page can fit even when a much smaller, repeatedly indented one cannot.
MAX_MARKDOWN_WORK = 256 * 1024 * 1024
MAX_MARKDOWN_CHARS = 32 * 1024 * 1024

_CONTINUATION = re.compile(r"\n(?=[^\n])")
_HEADING = re.compile(r"h\d+")
_ABSOLUTE_LINK = re.compile(r"[a-zA-Z][a-zA-Z0-9.+-]*:[^\s<>]*")
_FENCE_RUN = re.compile(r"`{3,}")


class _MarkdownifyHooks(Protocol):
    """Runtime hooks omitted from markdownify 1.2.4's type stubs."""

    def process_text(self, el: NavigableString, parent_tags: set[str]) -> str: ...
    def get_conv_fn_cached(self, tag_name: str) -> Callable[[Tag, str, set[str]], str] | None: ...
    def convert_a(self, el: Tag, text: str, parent_tags: set[str]) -> str: ...
    def convert_img(self, el: Tag, text: str, parent_tags: set[str]) -> str: ...


class _WhitespaceRules(Protocol):
    def should_remove_whitespace_inside(self, el: Tag) -> bool: ...
    def should_remove_whitespace_outside(self, el: PageElement | None) -> bool: ...
    def strip_pre(self, text: str) -> str: ...


_whitespace = cast(_WhitespaceRules, markdownify)


def _skip_string(el: NavigableString, parent: Tag) -> bool:
    if isinstance(el, (Comment, Doctype)):
        return True
    if el.strip():
        return False
    before, after = el.previous_sibling, el.next_sibling
    return (
        ((before is None or after is None) and _whitespace.should_remove_whitespace_inside(parent))
        or _whitespace.should_remove_whitespace_outside(before)
        or _whitespace.should_remove_whitespace_outside(after)
    )


def _attribute(tag: Tag, name: str) -> str | None:
    value = tag.attrs[name] if name in tag.attrs else None
    return value if isinstance(value, str) else None


def _limit(metric: str, limit: int) -> RecordLimitError:
    return RecordLimitError(
        f"Markdown conversion exceeds {metric} limit of {limit} characters. Request a smaller page or use text output.",
        refusal=ResponseRefusedReason.SIZE_LIMIT,
    )


def _check_size(chars: int) -> None:
    if chars > MAX_MARKDOWN_CHARS:
        raise _limit("size", MAX_MARKDOWN_CHARS)


@dataclass(slots=True)
class _Frame:
    """One open element. Keep only the ancestor flags the pinned hooks use."""

    tag: Tag
    context: set[str]
    children: Iterator[PageElement] = field(init=False)
    parts: list[str] = field(default_factory=list)
    chars: int = 0
    next_item: int = 1
    cells: int = 0
    has_td: bool = False
    source: str | None = None

    def __post_init__(self) -> None:
        self.children = self.tag.children
        name = self.tag.name
        if name in {"li", "pre"}:
            self.context.add(name)
        if name in {"pre", "code", "kbd", "samp"}:
            self.context.add("_noformat")
        if name in {"td", "th"} or _HEADING.match(name):
            self.context.add("_inline")
        if name == "ol":
            start = _attribute(self.tag, "start")
            if start and start.isdecimal():
                self.next_item = int(start)
        if name == "source":
            self.source = _attribute(self.tag, "src")

    def append(self, fragment: str) -> None:
        """Keep the larger adjacent newline run, up to two, outside pre."""
        if not fragment:
            return
        if self.parts and "pre" not in self.context and fragment.startswith("\n") and self.parts[-1].endswith("\n"):
            previous = self.parts[-1]
            content = previous.rstrip("\n")
            # A newline-only child has a leading run and no trailing run.
            if content:
                boundary = "\n\n" if previous.endswith("\n\n") or fragment.startswith("\n\n") else "\n"
                self.parts[-1] = content
                self.chars -= len(previous) - len(content)
                fragment = boundary + fragment.lstrip("\n")
        self.chars += len(fragment)
        _check_size(self.chars)
        self.parts.append(fragment)

    def list_item(self, text: str) -> str:
        """Number direct children once, including empty items. All unordered levels use *."""
        bullet = "* "
        if self.tag.name == "ol":
            bullet = f"{self.next_item}. "
            self.next_item += 1
        text = text.strip()
        if not text:
            return "\n"
        if "\n" in text:
            # Preflight indentation before expanding continuation lines.
            lines = 1 + sum(1 for _ in _CONTINUATION.finditer(text))
            _check_size(len(text) + len(bullet) * lines + 1)
            text = _CONTINUATION.sub("\n" + " " * len(bullet), text)
        return f"{bullet}{text}\n"

    def row(self, text: str, parent: Tag, headers: set[int]) -> str:
        """Infer a header from the first row. Count nested cells as markdownify does."""
        row = "|" + text + "\n"
        if self.tag.find_previous_sibling() is not None:
            return row
        separator = "| " + " | ".join(["---"] * self.cells) + " |\n"
        if not self.has_td or parent.name != "tbody" or id(parent.parent) not in headers:
            return row + separator
        if parent.find_previous_sibling() is None:
            return "| " + " | ".join([""] * self.cells) + " |\n" + separator + row
        return row

    def video(self, text: str, parent_tags: set[str]) -> str:
        if "_inline" in parent_tags:
            return text
        source = _attribute(self.tag, "src") or self.source
        poster = _attribute(self.tag, "poster")
        if poster:
            text = f"![{text}]({poster})"
        return f"[{text}]({source})" if source else text


def _headers(soup: BeautifulSoup) -> set[int]:
    """Mark ancestors of thead once, including headers after a tbody."""
    result: set[int] = set()
    for header in soup.find_all("thead"):
        parent = header.parent
        while parent is not None and id(parent) not in result:
            result.add(id(parent))
            parent = parent.parent
    return result


class MarkdownConverter(markdownify.MarkdownConverter):
    """Use markdownify's formatting hooks without recursing through the DOM."""

    def __init__(self) -> None:
        super().__init__(
            heading_style=markdownify.ATX,
            bullets="*",
            escape_asterisks=False,
            escape_underscores=False,
            wrap=True,
            wrap_width=None,  # Reflow source line breaks but keep one line per paragraph.
            table_infer_header=True,
        )

    def convert_a(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        href = _attribute(el, "href")
        if not href:
            return text
        if not text.strip() or "_noformat" in parent_tags:
            # Keep the literal destination in code, and titles on empty links.
            title = _attribute(el, "title")
            suffix = ' "' + title.replace('"', r"\"") + '"' if title else ""
            label = text if "_noformat" in parent_tags else ""
            return f"[{label}]({href}{suffix})"
        if text.strip() == href and not _attribute(el, "title"):
            prefix, _, suffix = text.partition(href)
            link = f"<{href}>" if _ABSOLUTE_LINK.fullmatch(href) else f"[{href}]({href})"
            return prefix + link + suffix
        return cast(_MarkdownifyHooks, super()).convert_a(el, text, parent_tags)

    def convert_pre(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        """Keep fenced examples inside the generated code block."""
        if not text:
            return ""
        text = _whitespace.strip_pre(text)
        width = 1 + max((match.end() - match.start() for match in _FENCE_RUN.finditer(text)), default=2)
        _check_size(len(text) + 2 * width + 6)
        fence = "`" * width
        return f"\n\n{fence}\n{text}\n{fence}\n\n"

    def convert_img(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        # Inline mode drops the source even for a linked image in a table cell.
        return cast(_MarkdownifyHooks, super()).convert_img(el, text, parent_tags - {"_inline"})

    def convert_abbr(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        title = _attribute(el, "title")
        return f"{text} ({title})" if title else text

    def _finish(self, frame: _Frame, parent: _Frame | None, headers: set[int]) -> str:
        text = "".join(frame.parts)
        tag = frame.tag
        if parent is not None:
            if parent.source is None:
                parent.source = frame.source
            parent.cells += frame.cells + int(tag.name in {"td", "th"})
            parent.has_td |= frame.has_td or tag.name == "td"
            if tag.name == "li":
                return parent.list_item(text)
            if tag.name == "tr":
                return frame.row(text, parent.tag, headers)
            if tag.name == "video":
                return frame.video(text, parent.context)
        if tag.name in {"td", "th"} and "colspan" in tag.attrs:
            # Markdown has one cell per element.
            del tag["colspan"]
        if tag.name == "soup":
            # convert_soup is the entry point, not a tag formatting hook.
            return text
        hook = cast(_MarkdownifyHooks, self).get_conv_fn_cached(tag.name)
        return hook(tag, text, parent.context if parent is not None else set()) if callable(hook) else text

    def convert_soup(self, soup: BeautifulSoup) -> str:
        hooks = cast(_MarkdownifyHooks, self)
        headers = _headers(soup)
        stack = [_Frame(soup, set())]
        work = 0
        while stack:
            frame = stack[-1]
            child = next(frame.children, None)
            if child is None:
                stack.pop()
                fragment = self._finish(frame, stack[-1] if stack else None, headers)
            elif isinstance(child, Tag):
                if child.name != "head":
                    stack.append(_Frame(child, frame.context.copy()))
                continue
            elif isinstance(child, NavigableString):
                if _skip_string(child, frame.tag):
                    continue
                fragment = hooks.process_text(child, frame.context)
            else:
                raise ValueError("Unexpected HTML node during Markdown conversion")

            _check_size(len(fragment))
            work += len(fragment)
            if work > MAX_MARKDOWN_WORK:
                raise _limit("work", MAX_MARKDOWN_WORK)
            if not stack:
                return fragment
            stack[-1].append(fragment)
        raise RuntimeError("Markdown conversion ended before the document was rendered")
