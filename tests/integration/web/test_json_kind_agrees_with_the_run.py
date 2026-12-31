"""A pipeline built on the reported kind of an uploaded .json file reads every record of the file."""

from __future__ import annotations

from pathlib import Path

import pytest

from elspeth.web.blobs.sniff import detect_mime_type
from elspeth.web.composer.source_inspection import inspect_blob_content
from tests.helpers.source_check_run import validate_and_run


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b'{"rows":[\n{"id":1},\n{"id":2}\n]}', id="wrapped-one-record-per-line"),
        pytest.param(b'[\n{"id":1},\n{"id":2}\n]', id="list-one-record-per-line"),
        pytest.param(b'{"id":1}\n{"id":2}\n', id="json-lines"),
        pytest.param(b'\xef\xbb\xbf{"id":1}\n{"id":2}\n', id="json-lines-with-byte-order-mark"),
        pytest.param(b'{"id":0},\n{"id":1}\n{"id":2}\n', id="json-lines-first-damaged"),
    ],
)
async def test_the_reported_kind_loses_no_record(tmp_path: Path, content: bytes) -> None:
    mime_type = detect_mime_type(content)
    assert mime_type is not None
    facts = inspect_blob_content(content=content, filename="orders.json", mime_type=mime_type)
    options = {"format": facts.source_kind}
    if any("set data_key" in warning for warning in facts.warnings):
        options["data_key"] = "rows"

    outcome = await validate_and_run(
        tmp_path, content, plugin="json", filename="orders.json", mime_type=mime_type, options=options, upload=True
    )

    assert outcome.run is not None, outcome.validation
    assert (outcome.run["status"], outcome.values("rows", "id")) == ("completed", ["1", "2"])
