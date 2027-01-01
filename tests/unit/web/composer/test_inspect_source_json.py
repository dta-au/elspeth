"""Inspect stored JSON through the Composer tools, including the byte and record boundaries."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import pytest
import pytest_asyncio

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.contexts import SourceContext
from elspeth.contracts.freeze import deep_thaw
from elspeth.plugins.sources.json_source import JSONSource
from elspeth.web.blobs.service import BlobServiceImpl, LockedBlobContent
from elspeth.web.composer.tools._common import _source_options_for_prevalidation
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.composer.conftest import build_test_sessions_service
from tests.unit.web.composer.test_source_rebind_keeps_description import _empty_state, _execute

pytestmark = pytest.mark.asyncio
_BEGINNING = "Only the beginning of the file was inspected."
_EMPTY = "No whole record was found at the start of the file; it may be longer than the sample, or the records may be elsewhere."
_WRAPPED = (
    "The fields come from the first top-level array of objects, {}. "
    "If its entries are the records and this is one JSON document, set data_key to that name."
)


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[dict[str, Any]]:
    sessions = build_test_sessions_service(data_dir=tmp_path)
    engine = sessions._engine
    try:
        with engine.begin() as connection:
            ensure_test_identity(connection, identity_id="reader")
        session = await sessions.create_session("reader", "Inspect an export", "local")
        with fenced_operation_context(engine, str(session.id)) as operation:
            yield {
                "engine": engine,
                "data_dir": str(tmp_path),
                "session_id": str(session.id),
                "operation": operation,
                "authority": sessions.session_operation_authority,
            }
    finally:
        engine.dispose()


async def _inspect(env: dict[str, Any], body: bytes, *, lines: bool = False) -> dict[str, Any]:
    blob = await BlobServiceImpl(env["engine"], Path(env["data_dir"])).create_blob(
        UUID(env["session_id"]),
        "orders.jsonl" if lines else "orders.json",
        body,
        "application/x-jsonlines" if lines else "application/json",
        session_operation_context=env["operation"],
        origin=UserRequest(),
    )
    result = _execute("inspect_source", {"blob_id": str(blob.id)}, _empty_state(), env)
    assert result.success, result.validation.errors
    data = result.to_dict()["data"]
    assert data["byte_range_inspected"] == [0, min(8192, len(body))]
    assert data["redacted_identity"]["byte_size"] == str(len(body))
    return data


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16-le", "utf-16-be"])
async def test_cut_inside_a_character_keeps_only_complete_objects(env: dict[str, Any], encoding: str) -> None:
    mark = "\ufeff" if encoding.startswith("utf-16") else ""
    head = (mark + '[{"id":1,"name":"Éloïse"},{"id":2,"paid":true},{"later":"').encode(encoding)
    unit = 2 if mark else 1
    tail = ("x" * ((8192 - len(head)) // unit - 1) + '😀"}]').encode("utf-8" if encoding == "utf-8-sig" else encoding)
    data = await _inspect(env, head + tail)
    assert data["sample_row_count"] == 2
    assert data["observed_headers"] == ["id", "name", "paid"]
    assert data["inferred_types"] == {"id": "int", "name": "str", "paid": "bool"}
    assert data["warnings"] == [_BEGINNING]
    assert "Éloïse" not in json.dumps(data, ensure_ascii=False)


async def test_large_export_is_verified_once_and_only_the_prefix_is_kept(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    reads = []
    original = LockedBlobContent.read_verified

    def measure(content: LockedBlobContent, *, prefix_bytes: int | None) -> tuple[bytes, str, int]:
        prefix, digest, size = original(content, prefix_bytes=prefix_bytes)
        reads.append((prefix_bytes, len(prefix), size))
        return prefix, digest, size

    monkeypatch.setattr(LockedBlobContent, "read_verified", measure)
    body = b'[{"id":1},{"comment":"' + b"x" * 25_000_000 + b'"}]'
    data = await _inspect(env, body)
    assert reads == [(8192, 8192, len(body))]
    assert data["sample_row_count"] == 1
    assert data["inferred_types"] == {"id": "int"}
    assert data["warnings"] == [_BEGINNING]
    refused = _execute("get_blob_content", {"blob_id": data["redacted_identity"]["blob_id"]}, _empty_state(), env)
    assert not refused.success and refused.validation.errors[0].error_code == "blob_content_size_limit"


@pytest.mark.parametrize("prefix", ["", '{\n"rows":', '{"meta":{"nested":[{"wrong":1}]},"ids":[1],"empty":[],"rows":'])
async def test_stop_at_record_100_and_bind_the_selected_array(env: dict[str, Any], prefix: str, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"id": n} for n in range(100)] + [{"later": 2}] * 4900
    body = (prefix + json.dumps(rows) + ("}" if prefix else "")).encode()
    # Counting the returned rows alone would miss decoding record 101 and then slicing.
    sample = body[:8192].decode()
    decoded = []
    original = json.JSONDecoder.raw_decode

    def measure(decoder: json.JSONDecoder, s: str, idx: int = 0) -> tuple[Any, int]:
        value, end = original(decoder, s, idx)
        if s == sample and isinstance(value, dict) and ("id" in value or "later" in value):
            decoded.append(value)
        return value, end

    with monkeypatch.context() as probe:
        probe.setattr(json.JSONDecoder, "raw_decode", measure)
        data = await _inspect(env, body)
    assert decoded == rows[:100]
    assert data["sample_row_count"] == 100
    assert data["observed_headers"] == ["id"]
    assert data["inferred_types"] == {"id": "int"}
    assert _BEGINNING in data["warnings"]
    if prefix:
        assert _WRAPPED.format('"rows"') in data["warnings"]
        if "\n" not in prefix:
            assert data["source_kind"] == "unknown"
            assert any(w.startswith("json_or_jsonl_undecided") for w in data["warnings"])
        file = {"blob_id": data["redacted_identity"]["blob_id"]}
        page = _execute("get_blob_content", file, _empty_state(), env)
        assert page.success and '"rows":' in page.data["content"]
        options = {"schema": {"mode": "observed"}, "data_key": "rows"}
        bound = _execute(
            "set_source_from_blob",
            {**file, "options": options, "on_success": "rows", "on_validation_failure": "discard"},
            _empty_state(),
            env,
        )
        assert bound.success and bound.updated_state.sources["source"].options["data_key"] == "rows"


@pytest.mark.parametrize("head", ['[{"notes":"', '{\n"description":"'])
async def test_sample_ends_before_first_whole_record(env: dict[str, Any], head: str) -> None:
    tail = '"}]' if head.startswith("[") else '","rows":[{"later":1}]}'
    data = await _inspect(env, (head + "x" * 9000 + tail).encode())
    assert data["sample_row_count"] == 0
    assert data["observed_headers"] is data["inferred_types"] is None
    assert data["warnings"] == [_BEGINNING, _EMPTY]


@pytest.mark.parametrize("entry", [1, [{"nested": 1}]])
async def test_non_object_entries_never_supply_fields(env: dict[str, Any], entry: object) -> None:
    data = await _inspect(env, json.dumps([entry] * 5000).encode())
    assert data["sample_row_count"] == 0
    assert data["observed_headers"] is data["inferred_types"] is None
    assert data["warnings"] == [_BEGINNING, "No sampled entries are objects."]


@pytest.mark.parametrize("broken", [b',{"bad":!}', b" X", b",oops"])
async def test_bad_text_after_three_records(env: dict[str, Any], broken: bytes) -> None:
    body = b'[{"id":1},{"id":2},{"id":3}' + broken + b',{"later":4}]' + b" " * 8192
    data = await _inspect(env, body)
    assert data["sample_row_count"] == 3
    assert data["inferred_types"] == {"id": "int"}
    assert data["warnings"] == [_BEGINNING, "The text after record 3 could not be read. The JSON is malformed."]


@pytest.mark.parametrize(("prefix", "suffix"), [(b'{"paid":tru', b"e}]"), (rb'{"name":"\u12', b'34"}]'), (b'{"price":1e-', b"3}]")])
async def test_uncertain_tail_is_not_called_malformed(env: dict[str, Any], prefix: bytes, suffix: bytes) -> None:
    body = b'[{"id":1},' + prefix.rjust(8182) + suffix
    assert len(json.loads(body)) == 2
    data = await _inspect(env, body)
    assert data["sample_row_count"] == 1
    assert data["warnings"] == [_BEGINNING, "The text after record 1 could not be read. The sample may be cut off or malformed."]


async def test_cut_file_does_not_add_url_values_from_decoded_strings(env: dict[str, Any]) -> None:
    body = rb'[{"link":"https:\/\/example.com\/item"},{"notes":"' + b"x" * 9000 + b'"}]'
    data = await _inspect(env, body)
    assert data["observed_headers"] == ["link"]
    assert data["url_candidates"] is None
    assert data["url_candidate_count"] == 0


async def test_complete_documents_and_json_lines_keep_their_texts(env: dict[str, Any]) -> None:
    full = await _inspect(env, b'[{"id":1}]'.ljust(8192))
    assert full["inferred_types"] == {"id": "int"} and full["warnings"] == []
    wrapped = await _inspect(env, b'{"rows":[{"id":1}]}')
    assert wrapped["warnings"] == [_WRAPPED.format('"rows"')]
    bad = await _inspect(env, b'[{"id":1},')
    assert bad["sample_row_count"] == 0
    assert bad["warnings"] == [
        "json parse error (full content sampled, document is malformed): Expecting value: line 1 column 11 (char 10)"
    ]
    lines = await _inspect(env, b'{"id":1}\n2\n{"id":2}\n{"later":"' + b"x" * 9000 + b'"}', lines=True)
    assert lines["source_kind"] == "jsonl" and lines["sample_row_count"] == 2
    assert lines["inferred_types"] == {"id": "int"}
    assert lines["warnings"] == ["1 jsonl line(s) failed to parse as objects"]


@pytest.mark.parametrize("large", [True, False])
async def test_empty_array_name_needs_renaming(env: dict[str, Any], large: bool) -> None:
    body = json.dumps({"": [{"id": 1}], "note": "x" * (9000 if large else 0)}).encode()
    data = await _inspect(env, body)
    assert data["observed_headers"] == ["id"]
    assert "An array without a name cannot be selected. Give it a name in the file." in data["warnings"]
    assert all("data_key" not in warning for warning in data["warnings"])


@pytest.mark.parametrize("key", ["fields", "a'\n\t\\b", "a" * 300, 'München\\orders"\n'])
@pytest.mark.parametrize("large", [True, False])
async def test_named_array_advice_opens_the_records_that_supplied_the_fields(env: dict[str, Any], key: str, large: bool) -> None:
    entries = [{"id": "_id", "type": "int"}]
    body = json.dumps({key: entries, "records": [{"amount": 1}], "note": "x" * (270000 if large else 0)}).encode()
    data = await _inspect(env, body)
    assert data["observed_headers"] == ["id", "type"]
    [advice] = [warning for warning in data["warnings"] if "data_key" in warning]
    prefix, suffix = _WRAPPED.split("{}")
    selected = json.loads(advice.removeprefix(prefix).removesuffix(suffix))
    assert selected == key
    assert advice == _WRAPPED.format(json.dumps(key))
    file = {"blob_id": data["redacted_identity"]["blob_id"]}
    if large:
        refused = _execute("get_blob_content", file, _empty_state(), env)
        assert not refused.success and refused.validation.errors[0].error_code == "blob_content_size_limit"
    options = {"schema": {"mode": "observed"}, "data_key": selected}
    bound = _execute(
        "set_source_from_blob",
        {**file, "options": options, "on_success": "rows", "on_validation_failure": "discard"},
        _empty_state(),
        env,
    )
    assert bound.success, bound.validation.errors
    spec = bound.updated_state.sources["source"]
    source = JSONSource({**deep_thaw(_source_options_for_prevalidation(spec.options)), "on_validation_failure": spec.on_validation_failure})
    assert [row.row for row in source.load(Mock(spec=SourceContext))] == entries


@pytest.mark.parametrize(
    "start", [b'[{"id":1}]\n[{"id":2}]', b'{\n"rows":[{"id":1}] ["other"]}', b'{\n"rows":[{"id":1}]}\n{"rows":[{"id":2}]}']
)
async def test_pages_after_the_array_are_reported(env: dict[str, Any], start: bytes) -> None:
    data = await _inspect(env, start + b" " * 9000)
    assert data["sample_row_count"] == 1
    assert "The text after record 1 could not be read. The JSON is malformed." in data["warnings"]


@pytest.mark.parametrize("start", [b"[!", b"[NaN,", b'{\n"a":1 oops,"rows":[{}]}', b'{\n"rows" [{}]}'])
async def test_mistake_before_the_first_record(env: dict[str, Any], start: bytes) -> None:
    data = await _inspect(env, start + b" " * 9000)
    assert data["sample_row_count"] == 0
    assert "The JSON is malformed before the first record." in data["warnings"]
    assert _EMPTY not in data["warnings"]


@pytest.mark.parametrize("start", [b"[]", b"{\n}", b'{\n"rows":[],"note":"', b'{\n"data":{"rows":[{}]},"note":"'])
async def test_empty_or_nested_collection_does_not_claim_the_first_row_is_long(env: dict[str, Any], start: bytes) -> None:
    body = start + (b"x" * 9000 + b'"}' if start.endswith(b'"') else b" " * 9000)
    json.loads(body)
    data = await _inspect(env, body)
    assert data["warnings"] == [_BEGINNING, _EMPTY]


@pytest.mark.parametrize("rows", ['{"name":"本"}', '{"id":1},{"name":"本"}'])
async def test_an_encoding_of_plain_bytes_does_not_condemn_sound_json(env: dict[str, Any], rows: str) -> None:
    body = f'[{rows},{{"later":"{"x" * 9000}"}}]'.encode("iso2022_jp")
    json.loads(body.decode("iso2022_jp"))
    assert not [warning for warning in (await _inspect(env, body))["warnings"] if "The JSON is malformed" in warning]


async def test_wide_characters_without_a_mark_do_not_condemn_sound_json(env: dict[str, Any]) -> None:
    body = ('{\n "rows": [' + ", ".join(f'{{"id": {number}}}' for number in range(900)) + "]}").encode("utf-16-le")
    assert len(json.loads(body.decode("utf-16-le"))["rows"]) == 900
    assert not [warning for warning in (await _inspect(env, body))["warnings"] if "The JSON is malformed" in warning]


async def test_uncertain_encoding_does_not_condemn_sound_json(env: dict[str, Any]) -> None:
    body = ('[{"id":1},{"name":"表"},{"later":"' + "x" * 9000 + '"}]').encode("shift_jis")
    assert len(json.loads(body.decode("shift_jis"))) == 3
    data = await _inspect(env, body)
    assert data["sample_row_count"] == 1
    assert data["warnings"][0].startswith("binary_or_non_utf8_content:")
    assert data["warnings"][-1] == "The text after record 1 could not be read. The sample may be cut off or malformed."
