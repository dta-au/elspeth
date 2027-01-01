"""A stored JSON Lines file is bound as JSON Lines, whichever tool binds it.

The JSON source goes by the file name when it has no ``format``: it reads
``orders.json`` as one document, and a file of JSON Lines then gives no row.
The stored type of the file says better, so every tool that binds a file sets
the format. A format given in the call stands. Whoever decided the format, the
call is refused when the whole file proves that it cannot be read with it, and
the message names the way out. The server never changes the value.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import func, select

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import ToolResult
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.sessions.models import blobs_table
from tests.unit.web.composer import test_blob_inline_tools as blob_tools
from tests.unit.web.composer import test_file_inject_upload_only_tool_parity as parity
from tests.unit.web.composer.test_set_pipeline_candidate import _linear_args
from tests.unit.web.composer.test_source_rebind_keeps_description import _empty_state, _execute

blob_env = blob_tools.blob_env

_LINES = '{"id": 1}\n{"id": 2}\n'
_DOCUMENT = '[{"id": 1}, {"id": 2}]'
_JSON_LINES_TYPES = ("application/x-jsonlines", "application/jsonl", "text/jsonl")
_WAYS = (
    "set_source_from_blob",
    "set_source_from_blob naming the plugin",
    "set_pipeline",
    "set_pipeline with the user's text",
    "set_pipeline with the model's text",
)


def _file(env: dict[str, Any], way: str, filename: str, content: str, mime_type: str) -> dict[str, Any]:
    """The part of the call that names the file: a stored one, or its content."""
    if way.startswith("set_pipeline with"):
        return {"inline_blob": {"filename": filename, "content": content, "mime_type": mime_type}}
    return {"blob_id": _upload(env, filename, content, mime_type)}


def _upload(env: dict[str, Any], filename: str, content: str, mime_type: str) -> str:
    service = BlobServiceImpl(env["engine"], Path(env["data_dir"]))

    async def create() -> str:
        with patch("elspeth.web.blobs.service.run_sync_in_worker", parity._run_on_this_thread):
            record = await service.create_blob(
                UUID(env["session_id"]),
                filename,
                content.encode(),
                mime_type,
                created_by="user",
                source_description="uploaded",
                session_operation_context=env["operation"],
                origin=UserRequest(),
            )
        return str(record.id)

    return asyncio.run(create())


def _bind(
    env: dict[str, Any],
    way: str,
    file: dict[str, Any],
    *,
    plugin: str = "json",
    options: dict[str, Any] | None,
    state: CompositionState | None = None,
) -> ToolResult:
    source: dict[str, Any] = {**file, "on_success": "rows", "on_validation_failure": "discard"}
    if options is not None:
        source["options"] = {"schema": {"mode": "observed"}, **options}
    if way != "set_source_from_blob":
        source["plugin"] = plugin
    if way.startswith("set_pipeline"):
        content = file["inline_blob"]["content"] if "inline_blob" in file else ""
        return blob_tools.execute_tool(
            "set_pipeline",
            {**_linear_args(Path(env["data_dir"])), "source": source},
            state or _empty_state(),
            create_catalog_service(),
            data_dir=env["data_dir"],
            session_engine=env["engine"],
            session_id=env["session_id"],
            session_operation_context=env["operation"],
            session_operation_authority=env["authority"],
            user_message_id="user-message-1",
            user_message_content="Write some orders." if way.endswith("the model's text") else f"Use this:\n{content}",
            composer_model_identifier="test-model",
            composer_model_version="test-model-v1",
            composer_provider="test-provider",
            composer_skill_hash="a" * 64,
            tool_arguments_hash="b" * 64,
        )
    return _execute("set_source_from_blob", source, state or _empty_state(), env)


def _stored_files(env: dict[str, Any]) -> int:
    with env["engine"].connect() as conn:
        return conn.execute(select(func.count()).select_from(blobs_table)).scalar_one()


def _format(result: ToolResult) -> object:
    assert result.success is True, [error.message for error in result.validation.errors]
    options = result.updated_state.sources["source"].options
    return options["format"] if "format" in options else "not set"


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize("mime_type", _JSON_LINES_TYPES)
def test_every_way_of_binding_reads_json_lines_by_line(blob_env: dict[str, Any], way: str, mime_type: str) -> None:
    file = _file(blob_env, way, "orders.json", _LINES, mime_type)
    assert _format(_bind(blob_env, way, file, options={})) == "jsonl"


@pytest.mark.parametrize("way", _WAYS)
def test_a_json_document_gets_no_format(blob_env: dict[str, Any], way: str) -> None:
    file = _file(blob_env, way, "orders.json", _DOCUMENT, "application/json")
    assert _format(_bind(blob_env, way, file, options={})) == "not set"


@pytest.mark.parametrize("way", _WAYS)
def test_a_format_in_the_call_stands(blob_env: dict[str, Any], way: str) -> None:
    document = _file(blob_env, way, "orders.json", _DOCUMENT, "application/x-jsonlines")
    assert _format(_bind(blob_env, way, document, options={"format": "json"})) == "json"
    lines = _file(blob_env, way, "more.json", _LINES, "application/json")
    assert _format(_bind(blob_env, way, lines, options={"format": "jsonl"})) == "jsonl"


@pytest.mark.parametrize("way", _WAYS)
def test_a_null_format_is_no_format(blob_env: dict[str, Any], way: str) -> None:
    file = _file(blob_env, way, "orders.json", _LINES, "application/x-jsonlines")
    assert _format(_bind(blob_env, way, file, options={"format": None})) == "jsonl"


@pytest.mark.parametrize("way", _WAYS[1:])
def test_another_plugin_gets_no_json_format(blob_env: dict[str, Any], way: str) -> None:
    file = _file(blob_env, way, "orders.json", _LINES, "application/x-jsonlines")
    assert _format(_bind(blob_env, way, file, plugin="text", options={"column": "line"})) == "not set"


@pytest.mark.parametrize("way", _WAYS[:2])
def test_a_kept_format_is_refused_with_a_complete_retry(blob_env: dict[str, Any], way: str) -> None:
    document = _file(blob_env, way, "orders.json", _DOCUMENT, "application/json")
    bound = _bind(blob_env, way, document, options={"format": "json"}).updated_state
    lines = _file(blob_env, way, "more.json", _LINES, "application/x-jsonlines")
    rebound = _bind(blob_env, way, lines, options=None, state=bound)
    assert not rebound.success and rebound.updated_state is bound
    assert rebound.validation.errors[0].message == (
        "The file contains JSON Lines. Nothing was changed. "
        "Retry with all source options except blob_ref, including schema, set format to 'jsonl' and omit data_key."
    )
    assert _format(_bind(blob_env, way, lines, options={"format": "jsonl"}, state=bound)) == "jsonl"


@pytest.mark.parametrize("way", _WAYS[:2])
def test_a_format_the_server_set_needs_an_explicit_replacement(blob_env: dict[str, Any], way: str) -> None:
    lines = _file(blob_env, way, "orders.json", _LINES, "application/x-jsonlines")
    bound = _bind(blob_env, way, lines, options={}).updated_state
    document = _file(blob_env, way, "more.json", _DOCUMENT, "application/json")
    refused = _bind(blob_env, way, document, options=None, state=bound)
    assert not refused.success and refused.updated_state is bound
    assert refused.validation.errors[0].message == (
        "The file is one JSON document. Nothing was changed. "
        "Retry with all source options except blob_ref, including schema, and set format to 'json'."
    )
    assert _format(_bind(blob_env, way, document, options={"format": "json"}, state=bound)) == "json"


def test_same_file_kept_jsonl_without_a_list_has_no_rows(blob_env: dict[str, Any]) -> None:
    way = "set_source_from_blob"
    file = _file(blob_env, way, "one.json", '{\n"id": 1\n}', "application/json")
    bound = _bind(blob_env, way, file, options={"format": "jsonl"})
    assert bound.success
    refused = _bind(blob_env, way, file, options=None, state=bound.updated_state)
    assert not refused.success and refused.updated_state is bound.updated_state
    assert refused.validation.errors[0].message == (
        "The file is one JSON object. Nothing was changed. Retry with all source options except blob_ref, including schema, "
        "and set format to 'json'. Send data_key for the list of rows. If it holds none, this source cannot read it as rows."
    )


def test_explicit_jsonl_keeps_a_single_row_under_another_type(blob_env: dict[str, Any]) -> None:
    way = "set_source_from_blob"
    lines = _file(blob_env, way, "orders.jsonl", _LINES, "text/jsonl")
    bound = _bind(blob_env, way, lines, options={"format": "jsonl"}).updated_state
    row = _file(blob_env, way, "row.json", '{"id":3}', "application/json")
    assert _format(_bind(blob_env, way, row, options=None, state=bound)) == "jsonl"


@pytest.mark.parametrize("way", _WAYS[:2])
def test_a_format_chosen_for_a_file_is_kept_while_that_file_is_bound(blob_env: dict[str, Any], way: str) -> None:
    document = _file(blob_env, way, "orders.json", _DOCUMENT, "application/x-jsonlines")
    bound = _bind(blob_env, way, document, options={"format": "json"}).updated_state
    assert _format(_bind(blob_env, way, document, options=None, state=bound)) == "json"


_MISMATCH = "source_options_file_mismatch"
_DAMAGED = "If it is meant to be one document, it is damaged: tell the user instead."


_LONG_LINES = "".join(f'{{"id": {number}, "note": "{"x" * 40}"}}\n' for number in range(400))
_LONG_DOCUMENT = "[" + _LONG_LINES.rstrip().replace("\n", ",\n") + "]"


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize(
    ("content", "mime_type", "given", "fitting"),
    [
        pytest.param(_LINES, "application/x-jsonlines", "json", "jsonl", id="lines"),
        pytest.param(_LINES, "application/json", "json", "jsonl", id="lines-stored-as-a-document"),
        pytest.param(_LONG_LINES, "application/json", None, "jsonl", id="long-lines-stored-as-a-document-without-a-format"),
        pytest.param(_DOCUMENT, "application/json", "jsonl", "json", id="document"),
        pytest.param(_DOCUMENT, "application/x-jsonlines", "jsonl", "json", id="document-stored-as-lines"),
        pytest.param(_LONG_DOCUMENT, "application/x-jsonlines", None, "json", id="long-document-stored-as-lines-without-a-format"),
    ],
)
def test_a_format_that_cannot_read_the_file_is_refused_with_the_one_that_can(
    blob_env: dict[str, Any], way: str, content: str, mime_type: str, given: str | None, fitting: str
) -> None:
    file = _file(blob_env, way, "orders.json", content, mime_type)
    before = _empty_state()
    stored = _stored_files(blob_env)
    result = _bind(blob_env, way, file, options={} if given is None else {"format": given}, state=before)

    assert result.success is False
    (error,) = [error for error in result.validation.errors if error.error_code == _MISMATCH]
    used, holds, way_out = (
        ("json", "is not one JSON document", f"Send format 'jsonl' to read it line by line. {_DAMAGED}")
        if fitting == "jsonl"
        else ("jsonl", "is one JSON document", "Send format 'json'.")
    )
    reading = f"would read blob '{file['blob_id']}'" if "blob_id" in file else "source.inline_blob would be read"
    assert error.message.endswith(f"{reading} with format '{used}', but the file {holds}. Nothing was changed. {way_out}")
    assert error.message.count("Source 'source'") == 1
    assert result.updated_state.to_dict() == before.to_dict()
    assert _stored_files(blob_env) == stored

    assert _format(_bind(blob_env, way, file, options={"format": fitting})) == fitting
    assert _stored_files(blob_env) == stored + ("inline_blob" in file)


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize(
    "content",
    [
        pytest.param(_LONG_LINES, id="lines"),
        pytest.param('[{"id": 1}, {"id": 2}\n' + _LONG_LINES, id="lines-after-a-broken-list"),
        pytest.param(_LONG_DOCUMENT.replace("\n", " ") + "\n" + _LONG_LINES, id="lines-after-a-long-document"),
    ],
)
def test_a_long_file_of_lines_is_bound(blob_env: dict[str, Any], way: str, content: str) -> None:
    file = _file(blob_env, way, "orders.json", content, "application/x-jsonlines")
    assert _format(_bind(blob_env, way, file, options={})) == "jsonl"


@pytest.mark.parametrize("way", _WAYS[1:])
def test_lines_with_a_data_key_are_sent_to_json_lines_without_it(blob_env: dict[str, Any], way: str) -> None:
    file = _file(blob_env, way, "orders.json", _LINES, "application/json")
    result = _bind(blob_env, way, file, options={"data_key": "rows"})
    (error,) = [error for error in result.validation.errors if error.error_code == _MISMATCH]
    assert error.message.endswith(f"Send format 'jsonl' without data_key to read it line by line. {_DAMAGED}")


@pytest.mark.parametrize("way", _WAYS)
def test_a_document_with_a_mistake_is_not_sent_to_json_lines(blob_env: dict[str, Any], way: str) -> None:
    records = ",\n".join(f'{{"id": {number}}}' for number in range(50))
    content = "[\n" + records.replace('{"id": 9},', '{"id": 9}') + "\n]\n"
    file = _file(blob_env, way, "orders.json", content, "application/json")
    refused = _bind(blob_env, way, file, options={})
    assert refused.success is False
    (error,) = [error for error in refused.validation.errors if error.error_code == _MISMATCH]
    assert error.message.endswith(
        "with format 'json', but the file looks like one JSON document and has a mistake at line 12, column 1. Nothing was changed. "
        "Format 'jsonl' would lose rows. Have the file corrected; if it is the user's, tell them."
    )


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize("content", ["1\n2\n3\n", '"a"\n"b"\n'], ids=["numbers", "strings"])
def test_lines_that_no_format_reads_as_rows_are_not_sent_to_json_lines(blob_env: dict[str, Any], way: str, content: str) -> None:
    file = _file(blob_env, way, "orders.json", content, "application/json")
    assert _format(_bind(blob_env, way, file, options={"format": "json"})) == "json"


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize(
    ("content", "way_out"),
    [
        pytest.param(
            '{"rows": [{"id": 1}]}',
            "Send format 'jsonl' if the object is one row, or data_key with the name of the list that holds the rows.",
            id="on-one-line",
        ),
        pytest.param(
            '{"rows": [\n{"id": 1}\n]}',
            "Send data_key with the name of the list that holds the rows. If it holds none, this source cannot read it as rows.",
            id="over-many-lines",
        ),
    ],
)
def test_one_object_without_a_data_key_is_refused_with_the_ways_out(blob_env: dict[str, Any], way: str, content: str, way_out: str) -> None:
    file = _file(blob_env, way, "orders.json", content, "application/json")
    refused = _bind(blob_env, way, file, options={})
    assert refused.success is False
    (error,) = [error for error in refused.validation.errors if error.error_code == _MISMATCH]
    assert error.message.endswith(f"but the file is one JSON object and not a list. Nothing was changed. {way_out}")

    assert _format(_bind(blob_env, way, file, options={"data_key": "rows"})) == "not set"


@pytest.mark.parametrize(
    ("content", "patch"), [(_LONG_LINES, {"format": "json"}), (_LONG_LINES, {"format": None}), (_DOCUMENT, {"format": "jsonl"})]
)
def test_a_patch_to_a_format_that_cannot_read_the_file_is_refused(blob_env: dict[str, Any], content: str, patch: dict[str, Any]) -> None:
    fitting = "json" if content == _DOCUMENT else "jsonl"
    file = _file(blob_env, "set_source_from_blob", "orders.json", content, "application/json")
    bound = _bind(blob_env, _WAYS[1], file, options={"format": fitting}).updated_state
    result = _execute("patch_source_options", {"patch": patch}, bound, blob_env)
    assert result.success is False
    (error,) = [error for error in result.validation.errors if error.error_code == _MISMATCH]
    assert f"Nothing was changed. Send format '{fitting}'" in error.message
    assert result.updated_state.to_dict() == bound.to_dict()

    assert _format(_execute("patch_source_options", {"patch": {"format": fitting}}, bound, blob_env)) == fitting
    assert _format(_execute("patch_source_options", {"patch": {"encoding": "utf-8"}}, bound, blob_env)) == fitting


def test_a_patch_that_only_removes_the_data_key_is_checked(blob_env: dict[str, Any]) -> None:
    file = _file(blob_env, "set_source_from_blob", "orders.json", '{"rows": [{"id": 1}]}', "application/json")
    bound = _bind(blob_env, _WAYS[1], file, options={"data_key": "rows"}).updated_state
    result = _execute("patch_source_options", {"patch": {"data_key": None}}, bound, blob_env)
    assert result.success is False
    assert _MISMATCH in {error.error_code for error in result.validation.errors}
    assert result.updated_state.to_dict() == bound.to_dict()


def test_a_kept_format_that_cannot_read_the_new_file_is_refused(blob_env: dict[str, Any]) -> None:
    lines = _file(blob_env, "set_source_from_blob", "orders.json", _LINES, "application/json")
    bound = _bind(blob_env, "set_source_from_blob", lines, options={"format": "jsonl"}).updated_state
    document = _file(blob_env, "set_source_from_blob", "more.json", _DOCUMENT, "application/json")
    result = _bind(blob_env, "set_source_from_blob", document, options=None, state=bound)
    assert result.success is False
    assert _MISMATCH in {error.error_code for error in result.validation.errors}


@pytest.mark.parametrize("way", _WAYS[1:])
@pytest.mark.parametrize("given", [{}, {"format": "jsonl"}], ids=["no-format", "format-jsonl"])
def test_a_data_key_for_a_file_stored_as_json_lines_names_both_ways_out(blob_env: dict[str, Any], way: str, given: dict[str, Any]) -> None:
    advice = " The file is stored as JSON Lines. If it is one JSON document, send format 'json'; otherwise leave data_key out."
    file = _file(blob_env, way, "orders.json", '{"rows": [{"id": 1}, {"id": 2}]}', "application/x-jsonlines")
    refused = _bind(blob_env, way, file, options={"data_key": "rows", **given})
    assert refused.success is False
    (error,) = [error for error in refused.validation.errors if error.error_code == "plugin_options_invalid"]
    assert "data_key is not supported" in error.message
    assert error.message.endswith(advice)

    assert _format(_bind(blob_env, way, file, options={"data_key": "rows", "format": "json"})) == "json"
    assert _format(_bind(blob_env, way, file, options={})) == "jsonl"

    another_fault = _bind(blob_env, way, file, options={"data_key": "rows", "format": "json", "encoding": "no-such-codec"})
    assert another_fault.success is False
    assert all(advice not in error.message for error in another_fault.validation.errors)
