"""Options a rebind keeps are checked against the file they will read.

Omitted ``options`` keep the source's stored ones. When the new file differs,
``set_source_from_blob`` reads its header the way the kept options would. A
setting that does not fit refuses the call by name; nothing is chosen or
corrected for the caller. A header that cannot be read leaves the options in
place, and the result says they were not checked.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import ToolResult, build_set_pipeline_candidate, sources
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.composer.tools.sessions import SetPipelineCandidate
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
    return "# exported\n" * options.get("skip_rows", 0) + header + f"1{delimiter}10\n"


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
    assert f"kept settings ({', '.join(misfits)})" in error.message
    assert "Nothing was changed" in error.message
    assert "send options for it" in error.message
    # Setting names only: no column of either file, and no suggested value.
    for word in ("order_id", "email", "oid", "flexible", "\t", ";"):
        assert word not in error.message.replace("; ", " ")

    # The taught repair: look at the new file, send options for it.
    repaired = _call(blob_env, state, new_file, _OBSERVED)
    assert repaired.success is True, [error.message for error in repaired.validation.errors]


@pytest.mark.parametrize(
    "options",
    [
        {"schema": _ORDERS},
        {"delimiter": ";", "schema": _ORDERS},
        {"skip_rows": 2, "schema": {"mode": "fixed", "fields": ["order_id: int", "total: int"]}},
        {"field_mapping": {"order_id": "oid"}, "schema": {"mode": "flexible", "fields": ["oid: int"]}},
        {"columns": ["order_id", "total"], **_OBSERVED},
    ],
    ids=["columns", "delimiter", "skip-rows", "mapping", "headerless"],
)
def test_a_new_file_with_the_same_layout_keeps_the_options(blob_env: dict[str, Any], options: dict[str, Any]) -> None:
    state = _bound(blob_env, "a.csv", _first_file(options), options)
    kept = _call(blob_env, state, _upload_csv(blob_env, "b.csv", _first_file(options) + _first_file(options)[-5:]))

    assert kept.success is True, [error.message for error in kept.validation.errors]
    rebound = deep_thaw(kept.updated_state.sources["source"].options)
    assert {key: rebound[key] for key in options} == options
    assert _hints(kept) == [f"Source 'source' kept its stored options ({', '.join(sorted(options))}); send options to replace them all."]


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
    read = sources._locked_read_ready_blob

    def changed(*args: Any, **kwargs: Any) -> Any:
        record, data = read(*args, **kwargs)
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
        args["source"] = {**args["source"], "options": _OBSERVED, **binding}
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
