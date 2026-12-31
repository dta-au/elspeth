"""Pure Tier-3 parsing for an Azure AI Content Understanding ``result``.

No I/O. A Content Understanding result carries one or more ``contents`` —
documents (``kind: document``, page-ranged) or audio/video
(``kind: audioVisual``, time-ranged) — each with its own markdown, fields and
structural facets. ``parse_result_contents`` is the one boundary that reads the
external ``result``: it validates every member the transform interprets and
constructs ``ResultContents``, an owned value. Every structural violation
raises ``MalformedResponseError``; an absent optional facet is an empty
container, never fabricated. Helpers shared with Document Intelligence live in
``analyze_result``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from elspeth.contracts.malformed_response import MalformedResponseReason
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.plugins.transforms.azure.analyze_result import facet_list, flatten_fields
from elspeth.plugins.transforms.azure.errors import MalformedResponseError

_MAX_PAGE_NUMBER = 1_000_000


@dataclass(slots=True)
class ResultContents:
    """The validated ``result.contents`` of one row's analysis.

    This intermediate stays inside ``_project_result``. The final projection
    freezes only the configured outputs. Keeping the provider's content
    objects here avoids a second deep copy of a result of up to
    ``max_response_body_bytes``. The parse boundary validates
    ``markdown_parts`` and ``page_count``.
    """

    items: list[Mapping[str, Any]]
    markdown_parts: list[str]
    page_count: int

    def __len__(self) -> int:
        return len(self.items)

    def markdown(self) -> str:
        """Every content's markdown joined by a blank line ('' when none has any)."""
        return "\n\n".join(self.markdown_parts)

    def first_fields(self) -> dict[str, Any]:
        """Flattened ``fields`` of the first content ({} when there is no content).

        A single analyzed file produces one content, whose ``fields`` hold the
        analyzer's extraction schema. A result split into several contents keeps
        the rest reachable through the ``contents`` facet or ``result_field``.
        """
        if not self.items:
            return {}
        first = self.items[0]
        return flatten_fields(first["fields"] if "fields" in first else None)

    def facet(self, azure_key: str) -> list[Any]:
        """``contents[*][azure_key]`` lists concatenated in content order ([] when absent)."""
        combined: list[Any] = []
        for content in self.items:
            combined.extend(facet_list(content, azure_key))
        return combined

    def as_list(self) -> list[Mapping[str, Any]]:
        """The content objects themselves, for the ``contents`` facet."""
        return list(self.items)


@trust_boundary(
    tier=3,
    source="Azure Content Understanding analysis result (parsed JSON)",
    source_param="result",
    suppresses=("R1", "R5"),
    invariant=(
        "raises MalformedResponseError unless result.contents is a list of objects whose kind is document or "
        "audioVisual, whose markdown, when non-null, is a str, and whose document contents carry integer "
        "1 <= startPageNumber <= endPageNumber; never coerces"
    ),
    test_ref="tests/unit/plugins/transforms/azure/test_content_understanding.py::test_parse_result_contents_rejects_malformed_results",
    test_fingerprint="29181967b56349cf52b965fcba03d7da65b849b7325cb3e610ab27583596d911",
)
def parse_result_contents(result: Mapping[str, Any]) -> ResultContents:
    """Validate ``result.contents`` and construct the owned ``ResultContents``."""
    if "contents" not in result:
        raise MalformedResponseError("result.contents is required", reason=MalformedResponseReason.CU_CONTENTS_MISSING)
    contents = result["contents"]
    if not isinstance(contents, list):
        raise MalformedResponseError(
            f"result.contents must be list, got {type(contents).__name__}", reason=MalformedResponseReason.CU_CONTENTS_NOT_LIST
        )
    items: list[Mapping[str, Any]] = []
    markdown_parts: list[str] = []
    page_count = 0
    for content in contents:
        if not isinstance(content, Mapping):
            raise MalformedResponseError(
                f"result.contents entries must be objects, got {type(content).__name__}",
                reason=MalformedResponseReason.CU_CONTENT_NOT_OBJECT,
            )
        items.append(content)
        markdown = content.get("markdown")
        if markdown is not None:
            if not isinstance(markdown, str):
                raise MalformedResponseError(
                    f"contents[].markdown must be str, got {type(markdown).__name__}", reason=MalformedResponseReason.CU_MARKDOWN_NOT_STR
                )
            markdown_parts.append(markdown)
        if "kind" not in content:
            raise MalformedResponseError(
                "contents[].kind must be document or audioVisual, got missing", reason=MalformedResponseReason.CU_KIND_MISSING
            )
        kind = content["kind"]
        # Report the type or a fixed reason, never the provider's value: the
        # message lands in audit error records and the value is unbounded.
        if not isinstance(kind, str):
            raise MalformedResponseError(
                f"contents[].kind must be str, got {type(kind).__name__}", reason=MalformedResponseReason.CU_KIND_NOT_STR
            )
        if kind not in {"document", "audioVisual"}:
            raise MalformedResponseError(
                "contents[].kind must be document or audioVisual, got an unknown kind", reason=MalformedResponseReason.CU_KIND_UNKNOWN
            )
        if kind == "document":
            start = content.get("startPageNumber")
            end = content.get("endPageNumber")
            if type(start) is not int or type(end) is not int or not 1 <= start <= end <= _MAX_PAGE_NUMBER:
                raise MalformedResponseError(
                    "document contents require integer 1 <= startPageNumber <= endPageNumber",
                    reason=MalformedResponseReason.CU_PAGE_RANGE_INVALID,
                )
            page_count += end - start + 1
    return ResultContents(items=items, markdown_parts=markdown_parts, page_count=page_count)
