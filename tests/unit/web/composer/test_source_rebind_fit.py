"""Options a rebind keeps are checked against the file they will read.

Omitted ``options`` keep the source's stored ones. When the new file differs,
``set_source_from_blob`` reads its header the way the kept options would. A
setting that does not fit refuses the call by name; nothing is chosen or
corrected for the caller. When the start of the file does not show whether they
fit, the options stay in place and the result says they were not checked.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.plugins.sources.csv_source import CSVSource, CSVSourceConfig
from elspeth.web.composer.source_rebind_fit import FileSample, RebindFit, csv_rebind_fit, encoding_fit, shown_encoding
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import ToolResult, build_set_pipeline_candidate, sources
from elspeth.web.composer.tools._common import _source_options_for_prevalidation
from elspeth.web.composer.tools.blobs import _locked_read_ready_blob
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.composer.tools.sessions import SetPipelineCandidate
from tests.fixtures.factories import make_source_context
from tests.unit.web.composer import test_blob_inline_tools as blob_tools
from tests.unit.web.composer.test_set_pipeline_candidate import _linear_args, _trained_context
from tests.unit.web.composer.test_source_rebind_keeps_description import _empty_state, _execute, _upload_csv

blob_env = blob_tools.blob_env

_CODE = "source_options_file_mismatch"
_OBSERVED = {"schema": {"mode": "observed"}}
_ORDERS = {"mode": "flexible", "fields": ["order_id: int", "total: int"]}


def _call(env: dict[str, Any], state: CompositionState, blob_id: str, options: Mapping[str, Any] | None = None, **extra: Any) -> ToolResult:
    arguments = {"blob_id": blob_id, "on_success": "rows", "on_validation_failure": "discard", **extra}
    if options is not None:
        arguments["options"] = dict(options)
    return _execute("set_source_from_blob", arguments, state, env)


def _bound(env: dict[str, Any], filename: str, content: str, options: Mapping[str, Any], **extra: Any) -> CompositionState:
    result = _call(env, _empty_state(), _upload_csv(env, filename, content), options, **extra)
    assert result.success is True, [error.message for error in result.validation.errors]
    return result.updated_state


def _hints(result: ToolResult) -> list[str]:
    return [hint.text for hint in result.post_call_hints]


# (kept options, new file name, new file content, the settings that do not fit)
_MISFITS = [
    pytest.param({"schema": _ORDERS}, "b.csv", "name,email\nx,y\n", ("schema",), id="other-columns"),
    pytest.param(
        {"schema": {"mode": "fixed", "fields": ["order_id: int"]}}, "b.csv", "order_id,total\n1,2\n", ("schema",), id="fixed-extra"
    ),
    pytest.param(
        {"schema": {"mode": "flexible", "fields": ["order_id: int?", "total: int?"]}},
        "b.csv",
        "name,email\nx,y\n",
        ("schema",),
        id="no-optional-column-present",
    ),
    pytest.param(
        {"schema": {"mode": "observed", "required_fields": ["order_id"]}}, "b.csv", "name,email\nx,y\n", ("schema",), id="required-fields"
    ),
    pytest.param({"schema": _ORDERS}, "b.csv", "order_id,email\n1,y\n", ("schema",), id="one-column-gone"),
    pytest.param({"delimiter": ";", **_OBSERVED}, "b.csv", "order_id,total\n1,2\n", ("delimiter",), id="other-delimiter"),
    pytest.param({"delimiter": ";", **_OBSERVED}, "b.csv", "City, region\nBrisbane, QLD\n", ("delimiter",), id="one-column-of-text"),
    pytest.param({"delimiter": ";", **_OBSERVED}, "b.tsv", "order_id\ttotal\n1\t2\n", ("delimiter",), id="other-delimiter-tsv"),
    # The declared fields are there once the file is split, so only the delimiter is wrong.
    pytest.param({"delimiter": ";", "schema": _ORDERS}, "b.csv", "order_id,total\n1,2\n", ("delimiter",), id="delimiter-hides-columns"),
    pytest.param(
        {"delimiter": ";", "schema": _ORDERS}, "b.csv", "name,email\nx,y\n", ("delimiter", "schema"), id="other-delimiter-and-columns"
    ),
    pytest.param(
        {"field_mapping": {"order_id": "oid"}, **_OBSERVED}, "b.csv", "name,email\nx,y\n", ("field_mapping",), id="mapped-column-gone"
    ),
    pytest.param({"skip_rows": 1, "schema": _ORDERS}, "b.csv", "order_id,total\n1,2\n", ("skip_rows",), id="no-preamble"),
    pytest.param({"skip_rows": 5, **_OBSERVED}, "b.csv", "order_id,total\n1,2\n", ("skip_rows",), id="every-row-skipped"),
    pytest.param({"columns": ["order_id", "total"], **_OBSERVED}, "b.csv", "1,2,3\n4,5,6\n", ("columns",), id="headerless-width"),
    pytest.param({"columns": ["order_id", "total"], **_OBSERVED}, "b.csv", "order_id,total\n1,2\n", ("columns",), id="header-read-as-data"),
    pytest.param(
        {"columns": ["order_id", "total"], "delimiter": ";", **_OBSERVED}, "b.csv", "1,2\n3,4\n", ("delimiter",), id="headerless-delimiter"
    ),
]


def _first_file(options: Mapping[str, Any]) -> str:
    delimiter = options.get("delimiter", ",")
    header = "" if "columns" in options else f"order_id{delimiter}total\n"
    skip_rows = options.get("skip_rows", 0)
    assert type(skip_rows) is int
    return "# exported\n" * skip_rows + header + f"1{delimiter}10\n"


@pytest.mark.parametrize(("options", "filename", "content", "misfits"), _MISFITS)
def test_a_kept_setting_that_does_not_fit_the_new_file_is_refused(
    blob_env: dict[str, Any], options: dict[str, Any], filename: str, content: str, misfits: tuple[str, ...]
) -> None:
    state = _bound(blob_env, "a.csv", _first_file(options), options)
    new_file = _upload_csv(blob_env, filename, content)

    refused = _call(blob_env, state, new_file)

    assert refused.success is False
    assert refused.updated_state is state
    (error,) = [error for error in refused.validation.errors if error.error_code == _CODE]
    separator = "\t" if filename.endswith(".tsv") else ","
    if misfits == ("delimiter",):
        assert error.message == (
            "Nothing was changed. The kept delimiter does not split the file. "
            f"To split the columns, send all options except blob_ref and set delimiter to {separator!r}. "
            "To keep one column, send all options except blob_ref with the original delimiter."
        )
    else:
        assert "Nothing was changed" in error.message
        assert f"kept settings ({', '.join(misfits)})" in error.message
        assert "send options for it" in error.message
        if "delimiter" in misfits:
            assert f"send options with delimiter {separator!r}" in error.message
    # No column of either file or raw control character.
    for word in ("order_id", "email", "oid", "flexible", "\t", ";"):
        assert word not in error.message.replace("; ", " ")

    # The taught repair: look at the new file, send options for it.
    retry = {**options, "delimiter": separator} if misfits == ("delimiter",) else _OBSERVED
    repaired = _call(blob_env, state, new_file, retry)
    assert repaired.success is True, [error.message for error in repaired.validation.errors]


@pytest.mark.parametrize(
    "options",
    [
        {"schema": _ORDERS},
        {"delimiter": ";", "schema": _ORDERS},
        {"skip_rows": 2, "schema": {"mode": "fixed", "fields": ["order_id: int", "total: int"]}},
        {"field_mapping": {"order_id": "oid"}, "schema": {"mode": "flexible", "fields": ["oid: int"]}},
    ],
    ids=["columns", "delimiter", "skip-rows", "mapping"],
)
def test_a_new_file_with_the_same_layout_keeps_the_options(blob_env: dict[str, Any], options: dict[str, Any]) -> None:
    state = _bound(blob_env, "a.csv", _first_file(options), options)
    kept = _call(blob_env, state, _upload_csv(blob_env, "b.csv", _first_file(options) + _first_file(options)[-5:]))

    assert kept.success is True, [error.message for error in kept.validation.errors]
    rebound = deep_thaw(kept.updated_state.sources["source"].options)
    assert {key: rebound[key] for key in options} == options
    assert _hints(kept) == [f"Source 'source' kept its stored options ({', '.join(sorted(options))}); send options to replace them all."]


@pytest.mark.parametrize("keep", [True, False], ids=["kept", "supplied"])
def test_file_delimiter_is_refused_but_a_replacement_character_works(blob_env: dict[str, Any], keep: bool) -> None:
    state = _bound(blob_env, "a.csv", "x;y\n1;2\n", _OBSERVED)
    marker = {
        "blob_ref": _upload_csv(blob_env, "separator.csv", ";"),
        "mode": "inline_content",
        "sha256": hashlib.sha256(b";").hexdigest(),
    }
    if keep:
        source = state.sources["source"]
        state = replace(state, sources={"source": replace(source, options={**source.options, "delimiter": marker})})
    new_file = _upload_csv(blob_env, "b.csv", "x;y\n3;4\n")
    refused = _call(blob_env, state, new_file, None if keep else {**_OBSERVED, "delimiter": marker})
    assert refused.success is False
    assert refused.updated_state is state
    (error,) = [error for error in refused.validation.errors if error.error_code == "plugin_options_invalid"]
    assert error.message == "A CSV delimiter cannot come from a file. Write the character into the source options."

    repaired = _call(blob_env, state, new_file, {**_OBSERVED, "delimiter": ";"})
    assert repaired.success is True
    assert repaired.updated_state.sources["source"].options["delimiter"] == ";"
    assert repaired.updated_state.sources["source"].options["blob_ref"] == new_file


def test_one_declared_column_that_contains_the_usual_delimiter_still_fits(blob_env: dict[str, Any]) -> None:
    options = {"delimiter": "|", "schema": {"mode": "flexible", "fields": ["last_first: str"]}}
    state = _bound(blob_env, "a.csv", "last, first\nLee, Ann\n", options)
    assert _call(blob_env, state, _upload_csv(blob_env, "b.csv", "last, first\nRoy, Bo\n")).success is True


@pytest.mark.parametrize(
    "content",
    ["\n\n", 'order_id,"total\n1,2\n', "x" * 9000 + ",total\n1,2\n", "a,a\n1,2\n"],
    ids=["empty", "broken-quote", "longer-than-the-sample", "duplicate-names"],
)
def test_a_header_that_cannot_be_read_keeps_the_options_and_says_so(blob_env: dict[str, Any], content: str) -> None:
    state = _bound(blob_env, "a.csv", "order_id,total\n1,10\n", {"schema": _ORDERS})
    kept = _call(blob_env, state, _upload_csv(blob_env, "b.csv", content))

    assert kept.success is True, [error.message for error in kept.validation.errors]
    assert deep_thaw(kept.updated_state.sources["source"].options)["schema"] == _ORDERS
    kept_line, unchecked_line = _hints(kept)
    assert kept_line.startswith("Source 'source' kept its stored options (schema)")
    assert "were not checked against the new file" in unchecked_line


_LATIN = {"encoding": "latin-1", **_OBSERVED}
_HEADERLESS = {"columns": ["order_id", "total"], **_OBSERVED}


@pytest.mark.parametrize(
    ("options", "content", "checked"),
    [
        # Nothing names a column, so the first line read may be data.
        ({"skip_rows": 1, **_OBSERVED}, "order_id,total\n1,2\n3,4\n", False),
        ({"skip_rows": 1, "schema": _ORDERS}, "# exported\norder_id,total\n1,2\n", True),
        ({"skip_rows": 1, "field_mapping": {"order_id": "oid"}, **_OBSERVED}, "# exported\norder_id,total\n1,2\n", True),
        # The width fits. Whether the first line is a header, or the columns moved, is not in the file.
        (_HEADERLESS, "name,email\nx,y\n", False),
        (_HEADERLESS, "1,2\n3,4\n", False),
        # latin-1 reads any bytes, so reading them proves nothing beyond ASCII.
        (_LATIN, "order_id,note\n1,caf\u00e9\n", False),
        (_LATIN, "order_id,note\n1,cafe\n", True),
        ({"schema": _ORDERS}, "order_id,total\n1,2\n\u00e9,3\n", True),
        # One column may be a line that was never split.
        ({"delimiter": "|", **_OBSERVED}, "order_id;total\n1;2\n", False),
        ({"delimiter": "|", "schema": {"mode": "flexible", "fields": ["order_id: int"]}}, "order_id\n1\n", True),
    ],
    ids=[
        "skip-rows-observed",
        "skip-rows-declared",
        "skip-rows-mapped",
        "headerless-other-names",
        "headerless-same-width",
        "latin-1-beyond-ascii",
        "latin-1-ascii",
        "utf-8-beyond-ascii",
        "one-unnamed-column",
        "one-declared-column",
    ],
)
def test_options_that_only_seem_to_fit_are_reported_as_not_checked(
    blob_env: dict[str, Any], options: dict[str, Any], content: str, checked: bool
) -> None:
    state = _bound(blob_env, "a.csv", _first_file(options), options)
    kept = _call(blob_env, state, _upload_csv(blob_env, "b.csv", content))

    assert kept.success is True, [error.message for error in kept.validation.errors]
    rebound = deep_thaw(kept.updated_state.sources["source"].options)
    assert {key: rebound[key] for key in options} == options
    assert ("not checked against the new file" not in " ".join(_hints(kept))) is checked


@pytest.mark.parametrize("encoding", ["latin-1", "cp1252"])
@pytest.mark.parametrize("name", ["René", "Rene"])
def test_kept_encoding_names_the_other_reading_only_when_it_differs(blob_env, encoding, name):
    state = _bound(blob_env, "old.csv", "id;name\n1;Ana\n", {**_OBSERVED, "delimiter": ";", "encoding": encoding})
    new = _upload_csv(blob_env, "new.csv", f"id;name\n2;{name}\n")
    kept = _call(blob_env, state, new)
    assert kept.success and kept.updated_state.sources["source"].options["encoding"] == encoding
    if name.isascii():
        assert not kept.approval_notes and "utf-8" not in " ".join(_hints(kept))
        return
    (note,) = kept.approval_notes
    assert note in _hints(kept) and "not checked" in note
    assert "Reads as utf-8. Resend options except blob_ref with encoding=utf-8." in note
    options = _read_options(blob_env, kept.updated_state, "source")
    assert options.pop("blob_ref") == new
    options["encoding"] = "utf-8"
    retry = _call(blob_env, kept.updated_state, new, options)
    assert retry.success and not retry.approval_notes
    saved = retry.updated_state.sources["source"].options
    assert (saved["encoding"], saved["delimiter"], saved["blob_ref"]) == ("utf-8", ";", new)


def _read_options(env: dict[str, Any], state: CompositionState, component: str | None) -> dict[str, Any]:
    read = _execute("get_pipeline_state", {} if component is None else {"component": component}, state, env)
    assert read.success
    data = read.to_dict()["data"]
    source = data["source"] if component == "set_pipeline_arguments" else data["sources"]["source"]
    options = source["options"]
    assert ("blob_ref" in options) is (component != "set_pipeline_arguments")
    return options


@pytest.mark.parametrize("component", [None, "source", "set_pipeline_arguments"])
@pytest.mark.parametrize(("plugin", "content"), [("csv", "a,b\ncafé,2\n"), ("json", '[{"a":"café"}]'), ("text", "café")])
def test_kept_encoding_retry(blob_env: dict[str, Any], plugin: str, content: str, component: str | None) -> None:
    options = {**_OBSERVED, **({"column": "line"} if plugin == "text" else {})}
    state = _bound(blob_env, "a.csv", content.replace("é", "e"), {**options, "encoding": "ascii"}, plugin=plugin)
    stored = _read_options(blob_env, state, component)
    new = _upload_csv(blob_env, "b.csv", content)
    result = _call(blob_env, state, new, plugin=plugin)
    assert not result.success and result.updated_state is state
    assert result.validation.errors[0].error_code == _CODE
    message = result.validation.errors[0].message
    if "except blob_ref" in message:
        stored.pop("blob_ref", None)
    retry = _call(blob_env, state, new, {**stored, "encoding": "utf-8"}, plugin=plugin)
    assert retry.success, [error.message for error in retry.validation.errors]
    saved = retry.updated_state.sources["source"].options
    assert saved["encoding"] == "utf-8" and saved["blob_ref"] == new
    assert options.items() <= deep_thaw(saved).items()
    assert result.validation.errors[0].message == (
        "The kept encoding cannot read the new file. Nothing was changed. "
        "Retry with all source options except blob_ref, including schema, and set encoding to 'utf-8'. "
        "If the encoding is right and the file is damaged, send the same encoding."
    )


@pytest.mark.parametrize("component", [None, "source", "set_pipeline_arguments"])
@pytest.mark.parametrize("split", [True, False], ids=["split", "keep"])
def test_delimiter_retry_reads_the_chosen_columns(blob_env: dict[str, Any], component: str | None, split: bool) -> None:
    state = _bound(blob_env, "a.csv", "place\nPerth\n", {**_OBSERVED, "delimiter": ";"})
    stored = _read_options(blob_env, state, component)
    new = _upload_csv(blob_env, "b.csv", "city,region\nBrisbane,QLD\n")
    refused = _call(blob_env, state, new)
    assert not refused.success and refused.updated_state is state
    (error,) = [entry for entry in refused.validation.errors if entry.error_code == _CODE]
    assert error.message == (
        "Nothing was changed. The kept delimiter does not split the file. "
        "To split the columns, send all options except blob_ref and set delimiter to ','. "
        "To keep one column, send all options except blob_ref with the original delimiter."
    )
    stored.pop("blob_ref", None)
    if split:
        stored["delimiter"] = ","
    retry = _call(blob_env, state, new, stored)
    assert retry.success, [entry.message for entry in retry.validation.errors]
    source = retry.updated_state.sources["source"]
    assert source.options["blob_ref"] == new and source.options["delimiter"] == stored["delimiter"]
    config = deep_thaw(_source_options_for_prevalidation(source.options))
    reader = CSVSource({**config, "on_validation_failure": source.on_validation_failure})
    expected = ["Brisbane", "QLD"] if split else ["Brisbane,QLD"]
    assert [list(row.row.values()) for row in reader.load(make_source_context())] == [expected]


def test_delimiter_and_encoding_are_both_named_and_repaired_together(blob_env: dict[str, Any]) -> None:
    state = _bound(blob_env, "a.csv", "id;name\n1;Amy\n", {**_OBSERVED, "delimiter": ";", "encoding": "ascii"})
    new = _upload_csv(blob_env, "b.csv", "id,name\n2,Zoë\n")
    refused = _call(blob_env, state, new)
    assert not refused.success and refused.updated_state is state
    (error,) = [entry for entry in refused.validation.errors if entry.error_code == _CODE]
    assert "set encoding to 'utf-8'" in error.message and "To split the columns, set delimiter to ','." in error.message
    options = {**_OBSERVED, "encoding": "utf-8", "delimiter": ","}
    retry = _call(blob_env, state, new, options)
    assert retry.success and options.items() <= deep_thaw(retry.updated_state.sources["source"].options).items()


@pytest.mark.parametrize(("encoding", "misfits"), [("ascii", "schema, encoding"), ("latin-1", "schema")])
def test_schema_retry_distinguishes_unreadable_bytes_from_an_uncertain_encoding(
    blob_env: dict[str, Any], encoding: str, misfits: str
) -> None:
    state = _bound(blob_env, "a.csv", "order_id,total\n1,10\n", {"schema": _ORDERS, "encoding": encoding})
    new = _upload_csv(blob_env, "b.csv", "name,email\nZoë,y\n")
    refused = _call(blob_env, state, new)
    assert not refused.success and refused.updated_state is state
    (error,) = [entry for entry in refused.validation.errors if entry.error_code == _CODE]
    assert f"kept settings ({misfits})" in error.message
    assert "The file reads as 'utf-8'. Send this encoding and a schema matching its columns" in error.message
    options = {**_OBSERVED, "encoding": "utf-8"}
    retry = _call(blob_env, state, new, options)
    assert retry.success and options.items() <= deep_thaw(retry.updated_state.sources["source"].options).items()


def test_every_kept_setting_that_misses_names_an_unreadable_encoding() -> None:
    def fit(content: bytes, **options: Any) -> RebindFit:
        config = {"path": "b.csv", "on_validation_failure": "discard", "schema": _OBSERVED["schema"], **options}
        return csv_rebind_fit(
            CSVSourceConfig.from_dict(config), FileSample(content=content, filename="b.csv", mime_type="text/csv", size_bytes=len(content))
        )

    assert fit(b"1,2,\xe9\n", columns=["a", "b"]).misfits == ("columns", "encoding")
    # Wider characters read as single bytes prove nothing about UTF-8.
    wide = FileSample(content="name,email\n".encode("utf-16-le"), filename="b.csv", mime_type="text/csv", size_bytes=22)
    assert encoding_fit("utf-8", wide) == RebindFit(checked=False) and shown_encoding(wide) is None


@pytest.mark.parametrize(("encoding", "text"), [("utf-8", "name,email\nZoë,y\n"), ("latin-1", "name,email\nZoe,y\n")])
def test_a_schema_misfit_in_a_proven_encoding_says_nothing_about_the_encoding(blob_env: dict[str, Any], encoding: str, text: str) -> None:
    state = _bound(blob_env, "a.csv", "order_id,total\n1,10\n", {"schema": _ORDERS, "encoding": encoding})
    refused = _call(blob_env, state, _upload_csv(blob_env, "b.csv", text))
    (error,) = [entry for entry in refused.validation.errors if entry.error_code == _CODE]
    assert "kept settings (schema)" in error.message and "encoding" not in error.message


def test_bytes_the_kept_encoding_cannot_read_are_distinct_from_a_cut_character() -> None:
    def fit(content: bytes, *, complete: bool = False, **options: Any) -> RebindFit:
        config = {"path": "b.csv", "on_validation_failure": "discard", "schema": _ORDERS, **options}
        size = len(content) if complete else len(content) + 100
        return csv_rebind_fit(CSVSourceConfig.from_dict(config), FileSample(content, "b.csv", "text/csv", size))

    table = "order_id,total\n1,caf\u00e9"
    assert fit(table.encode()) == RebindFit(checked=True)
    assert fit(table.encode("latin-1") + b"\n2,3\n") == RebindFit(checked=True, misfits=("encoding",))
    # The sample may end inside a character.
    assert fit(table.encode()[:-1]) == RebindFit(checked=True)
    # A proven misfit is still refused.
    assert fit(b"name,email\ncaf\xe9,y\n") == RebindFit(checked=True, misfits=("schema", "encoding"))
    assert fit("name,email\ncaf\u00e9,y\n".encode(), encoding="latin-1") == RebindFit(checked=True, misfits=("schema",))
    # No complete header in this reading until EOF. UTF-8 cannot restore the declared fields either.
    other = b"name,email\nxy,y\n"
    assert fit(other, encoding="utf-16-le") == RebindFit(checked=False)
    assert fit(other, complete=True, encoding="utf-16-le") == RebindFit(checked=True, misfits=("schema",))


@pytest.mark.parametrize(("encoding", "checked"), [("latin-1", False), ("utf-8", True)])
def test_a_kept_encoding_is_judged_the_same_way_for_json(blob_env: dict[str, Any], encoding: str, checked: bool) -> None:
    options = {"encoding": encoding, **_JSON_ORDERS}
    state = _bound(blob_env, "a.json", json.dumps([_ORDER]), options, plugin="json")
    second = json.dumps([{**_ORDER, "note": "caf\u00e9"}], ensure_ascii=False)
    kept = _call(blob_env, state, _upload_csv(blob_env, "b.json", second), plugin="json")
    assert kept.success is True, [error.message for error in kept.validation.errors]
    assert ("not checked against the new file" not in " ".join(_hints(kept))) is checked


def test_the_same_file_is_not_checked_again(blob_env: dict[str, Any]) -> None:
    """The settings already belong to this file, whatever they say about it."""
    first = _upload_csv(blob_env, "a.csv", "name,email\nx,y\n")
    copy = _upload_csv(blob_env, "copy.csv", "name,email\nx,y\n")
    state = _call(blob_env, _empty_state(), first, {"schema": _ORDERS}).updated_state
    for blob_id in (first, copy):
        again = _call(blob_env, state, blob_id)
        assert again.success is True
        assert "not checked" not in " ".join(_hints(again))


def test_a_promise_about_the_earlier_file_is_dropped_out_loud(blob_env: dict[str, Any]) -> None:
    state = _bound(blob_env, "a.csv", "order_id,total\n1,10\n", _OBSERVED)
    source = state.sources["source"]
    promised = replace(source, options={**source.options, "schema": {"mode": "observed", "guaranteed_fields": ["order_id"]}})
    state = replace(state, sources={"source": promised})

    moved = _call(blob_env, state, _upload_csv(blob_env, "b.csv", "name,email\nx,y\n"))

    assert moved.success is True
    assert deep_thaw(moved.updated_state.sources["source"].options)["schema"] == {"mode": "observed"}
    (promise,) = [line for line in _hints(moved) if "promise" in line]
    assert "was dropped" in promise
    assert "order_id" not in promise
    same = _call(blob_env, state, source.options["blob_ref"])
    assert not [line for line in _hints(same) if "promise" in line]


_JSON_ORDERS = {"schema": _ORDERS}


@pytest.mark.parametrize(
    ("options", "first", "second", "misfits"),
    [
        (_JSON_ORDERS, '[{"order_id": 1, "total": 2}]', '[{"name": "x"}]', ("schema",)),
        (_JSON_ORDERS, '[{"order_id": 1, "total": 2}]', '[{"order_id": 3}]', ("schema",)),
        (
            {"schema": {"mode": "fixed", "fields": ["order_id: int"]}},
            '[{"order_id": 1}]',
            '[{"order_id": 1, "total": 2}]',
            ("schema",),
        ),
        ({"data_key": "rows", **_JSON_ORDERS}, '{"rows": [{"order_id": 1, "total": 2}]}', '[{"order_id": 1, "total": 2}]', ("data_key",)),
        (_JSON_ORDERS, '[{"order_id": 1, "total": 2}]', '[{"total": 3, "order_id": 4, "note": "n"}]', ()),
        (_JSON_ORDERS, '[{"order_id": 1, "total": 2}]', "[]", None),
        (_JSON_ORDERS, '[{"order_id": 1, "total": 2}]', "not json", None),
    ],
    ids=["other-keys", "one-key-gone", "fixed-extra", "selection", "same-layout", "no-records", "unreadable"],
)
def test_json_records_are_checked_by_their_keys(
    blob_env: dict[str, Any], options: dict[str, Any], first: str, second: str, misfits: tuple[str, ...] | None
) -> None:
    state = _bound(blob_env, "a.json", first, options, plugin="json")
    result = _call(blob_env, state, _upload_csv(blob_env, "b.json", second), plugin="json")

    if misfits:
        assert result.success is False
        (error,) = [error for error in result.validation.errors if error.error_code == _CODE]
        assert f"kept settings ({', '.join(misfits)})" in error.message
        return
    assert result.success is True, [error.message for error in result.validation.errors]
    assert ("not checked against the new file" in " ".join(_hints(result))) is (misfits is None)


def _long(first: Mapping[str, Any], count: int = 600) -> str:
    """A JSON array well over the 8 KiB sample whose records all look like ``first``."""
    text = json.dumps([dict(first)] * count, ensure_ascii=False)
    assert len(text.encode()) > 12_000
    return text


_ORDER = {"order_id": 1, "total": 2}


def _cut_character() -> str:
    """An array whose 8 KiB sample ends between the two bytes of a character."""
    text = _long({**_ORDER, "note": "é" * 31})
    with pytest.raises(UnicodeDecodeError):
        text.encode()[:8192].decode()
    return text


_WRAPPED = {"data_key": "rows", **_JSON_ORDERS}


@pytest.mark.parametrize(
    ("options", "second", "expected"),
    [
        (_JSON_ORDERS, _long(_ORDER), "fits"),
        (_JSON_ORDERS, _long({"name": "x", "email": "y"}), "schema"),
        (_WRAPPED, '{"meta": {"rows": [1]}, "rows": ' + _long(_ORDER) + "}", "fits"),
        (_WRAPPED, '{"meta": {"rows": [1]}, "rows": ' + _long({"name": "x", "email": "y"}) + "}", "schema"),
        (_WRAPPED, _long(_ORDER), "data_key"),
        (_JSON_ORDERS, _cut_character(), "fits"),
        (_JSON_ORDERS, json.dumps([_ORDER]) + "\n" + _long(_ORDER), "fits"),
        (_JSON_ORDERS, "[" + json.dumps(_ORDER) + ",oops" + " " * 9000, "fits"),
        # A byte-order mark is not part of the first record.
        (_JSON_ORDERS, "\ufeff" + _long(_ORDER), "fits"),
        # The first record does not end inside the sample.
        (_JSON_ORDERS, _long({**_ORDER, "note": "x" * 9000}, 2), "unchecked"),
        (_WRAPPED, '{"meta": "' + "x" * 9000 + '", "rows": [{"order_id": 1, "total": 2}]}', "unchecked"),
        # No record can be read, and no kept setting is to blame for it.
        (_JSON_ORDERS, "[{order_id: 1}, " + _long(_ORDER)[1:], "unchecked"),
        (_JSON_ORDERS, "[" * 9000, "unchecked"),
    ],
    ids=[
        "same-keys",
        "other-keys",
        "selected-same-keys",
        "selected-other-keys",
        "selection-gone",
        "sample-ends-inside-a-character",
        "two-pages-keep-the-first-record",
        "mistake-after-a-whole-record",
        "byte-order-mark",
        "first-record-too-large",
        "array-starts-too-late",
        "malformed",
        "too-deep",
    ],
)
def test_a_json_array_longer_than_the_sample_is_checked_by_its_first_records(
    blob_env: dict[str, Any], options: dict[str, Any], second: str, expected: str
) -> None:
    first = json.dumps({"rows": [_ORDER]} if "data_key" in options else [_ORDER])
    state = _bound(blob_env, "a.json", first, options, plugin="json")
    result = _call(blob_env, state, _upload_csv(blob_env, "b.json", second), plugin="json")

    if expected not in ("fits", "unchecked"):
        assert result.success is False
        assert result.updated_state is state
        (error,) = [error for error in result.validation.errors if error.error_code == _CODE]
        assert f"kept settings ({expected})" in error.message
        return
    assert result.success is True, [error.message for error in result.validation.errors]
    assert ("not checked against the new file" in " ".join(_hints(result))) is (expected == "unchecked")


def test_a_new_file_that_is_gone_or_changed_is_refused(blob_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    state = _bound(blob_env, "a.csv", "order_id,total\n1,10\n", {"schema": _ORDERS})
    second = _upload_csv(blob_env, "b.csv", "order_id,total\n2,20\n")

    def changed(*args: Any, **kwargs: Any) -> Any:
        record, data = _locked_read_ready_blob(*args, **kwargs)
        assert record is not None
        return {**record, "content_hash": "0" * 64}, data

    monkeypatch.setattr(sources, "_locked_read_ready_blob", changed)
    result = _call(blob_env, state, second)
    assert [error.error_code for error in result.validation.errors if error.component == "rejected_mutation"] == ["source_blob_changed"]
    monkeypatch.undo()

    Path(_call(blob_env, state, second).updated_state.sources["source"].options["path"]).unlink()
    result = _call(blob_env, state, second)
    assert [error.error_code for error in result.validation.errors if error.component == "rejected_mutation"] == ["source_blob_unavailable"]
    assert result.updated_state is state


def test_the_longest_hint_is_admitted(blob_env: dict[str, Any]) -> None:
    """Every csv option kept under a source name of the maximum length."""
    options = {
        "columns": ["order_id", "total"],
        "delimiter": ";",
        "encoding": "latin-1",
        "field_mapping": {"order_id": "oid"},
        "skip_rows": 1,
        "snapshot_for_resume": True,
        **_OBSERVED,
    }
    name = "a" * 38
    state = _bound(blob_env, "a.csv", "# exported\n1;10\n", options, source_name=name)
    kept = _call(blob_env, state, _upload_csv(blob_env, "b.csv", "\n\n"), source_name=name)
    assert kept.success is True, [error.message for error in kept.validation.errors]
    assert [line for line in _hints(kept) if "snapshot_for_resume" in line]


def test_the_refusal_has_a_served_explanation() -> None:
    explained = explain_validation_code(_CODE)
    assert explained is not None
    assert "options" in explained[1]


def test_a_source_with_a_file_and_new_content_is_repaired_by_keeping_one(blob_env: dict[str, Any]) -> None:
    """``source_binding_ambiguous`` on a whole proposal, with real files behind both bindings."""
    uploaded = _upload_csv(blob_env, "a.csv", "text\nhello\n")
    inline = {"filename": "b.csv", "mime_type": "text/csv", "content": "text\nhello\n"}

    def propose(**binding: Any) -> SetPipelineCandidate:
        args = _linear_args(Path(blob_env["data_dir"]))
        args["source"] = {**args["source"], "plugin": "csv", "options": _OBSERVED, **binding}
        context = _trained_context(
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )
        return build_set_pipeline_candidate(args, _empty_state(), context)

    refused = propose(blob_id=uploaded, inline_blob=inline)
    assert "source_binding_ambiguous" in {error.error_code for error in refused.result.validation.errors}
    explained = explain_validation_code("source_binding_ambiguous")
    assert explained is not None
    assert "either an existing blob_id or new inline_blob content, never both" in explained[1]
    kept = propose(blob_id=uploaded)
    assert kept.acceptable, [(error.error_code, error.message) for error in kept.result.validation.errors]


@pytest.mark.parametrize("kept", [";", "\t"])
@pytest.mark.parametrize(
    ("content", "is_misfit"),
    [
        ("a,b\n1,2\n3,4\n", True),
        ("a,b\n1,2\n3,4,5\n6,7\n", True),
        ("a,b\n1\n3,4\n", True),
        ("a,b\n", True),
        ('"name, first"\nAnn\nBob\n', False),
        ("name, first\nAnn\nBob\n", False),
    ],
    ids=["clean", "ragged", "short-record", "header-only", "quoted-name", "plain-name"],
)
def test_a_kept_delimiter_stands_only_where_no_record_splits(kept: str, content: str, is_misfit: bool) -> None:
    """One irregular record does not turn a comma file into a file with one column."""
    config = CSVSourceConfig.from_dict(
        {"path": "new.csv", "delimiter": kept, "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    )
    raw = content.encode()
    assert ("delimiter" in csv_rebind_fit(config, FileSample(raw, "new.csv", "text/csv", len(raw))).misfits) is is_misfit


def test_blank_lines_before_the_header_hide_no_record() -> None:
    """``skip_rows`` counts blank lines too, so the first record after the header is looked at."""
    config = CSVSourceConfig.from_dict(
        {"path": "new.csv", "delimiter": ";", "skip_rows": 2, "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    )
    raw = b"title\n\nid,qty\n1,2\n3\n"
    assert "delimiter" in csv_rebind_fit(config, FileSample(raw, "new.csv", "text/csv", len(raw))).misfits
