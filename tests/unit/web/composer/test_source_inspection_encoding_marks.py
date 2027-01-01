from __future__ import annotations

import pytest

from elspeth.web.blobs.sniff import detect_mime_type
from elspeth.web.composer.source_inspection import _decode_sample, inspect_blob_content

_UTF7 = b"+/v8-" + '[{"city":"Zürich"}]'.encode("utf-7")
_SUPPORTED = ("utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")


def test_marked_utf7_inspection_returns_actionable_bounded_facts() -> None:
    assert _UTF7.decode("utf-7") == '\ufeff[{"city":"Zürich"}]'
    mime_type = detect_mime_type(_UTF7)

    facts = inspect_blob_content(content=_UTF7, filename="x.json", mime_type=mime_type or "text/plain")

    assert mime_type == "text/plain"
    assert facts.sample_row_count == 0
    assert facts.observed_headers is None
    assert facts.url_candidates == ()
    assert facts.warnings == ("Marked UTF-7 text is not supported; save it as UTF-8, UTF-16, or UTF-32 and upload it again.",)


@pytest.mark.parametrize("encoding", _SUPPORTED)
def test_supported_marked_json_and_cut_character_controls(encoding: str) -> None:
    body = ('\ufeff[{"city":"Zürich"}]').encode(encoding)

    assert detect_mime_type(body) == "application/json"
    facts = inspect_blob_content(content=body, filename="x.json", mime_type="application/json")
    assert facts.inferred_types == {"city": "str"}
    assert detect_mime_type(body + b"\xff") == "application/octet-stream"

    cut = ("\ufeffA😀").encode(encoding)[:-1]
    assert _decode_sample(cut, truncated=True)[0] == "A"
