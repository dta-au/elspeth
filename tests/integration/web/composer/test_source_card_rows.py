"""Single-file source reviews use the rows the configured reader sees."""

from pathlib import Path

import pytest

from elspeth.web.composer.csv_source_sample import FILE_READERS, READ_SETTINGS, source_card_summary, source_read_settings
from elspeth.web.composer.state import SourceSpec
from tests.helpers import execution_custody
from tests.integration.web.composer.test_approved_source_file import _connect, _create, _ready, _turn
from tests.integration.web.composer.test_review_card_text import _accept_proposals, _approve_and_run, _mode
from tests.integration.web.composer.test_source_questions_survive_model_rewrites import _pipeline, _session

execution_fixture = execution_custody.execution_fixture
_OBSERVED = {"mode": "observed"}
_ROWS = "colour,size\nred,1\nblue,2\n"


async def _prepare(s):
    s.app.state.execution_service._blob_service = s.app.state.blob_service
    await s.answer_source_card()
    await _ready(s)
    step = _pipeline(s.session_id, {})["nodes"][0]
    [reply, *_] = await _turn(s, "Keep every field.", ("upsert_node", step))
    assert reply["success"], reply


async def _bind(s, mode, filename, mime, content, options, *, request=None):
    create = ("create_blob", {"filename": filename, "mime_type": mime, "content": content})
    [made, *_] = await _turn(s, request or "Save this file:\n" + content, create)
    assert made["success"], made
    await _mode(s, mode)
    blob = made["data"]["blob_id"]
    tool, args = _connect(blob)
    args["options"] = {"schema": _OBSERVED, **options}
    await _turn(s, "Connect the file.", (tool, args))
    await _accept_proposals(s)
    [card] = await s.cards()
    assert card["kind"] == "invented_source"
    assert card["llm_draft"] == content
    return blob, card


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize("inline", [True, False])
async def test_card_counts_only_the_six_saved_rows(tmp_path, monkeypatch, execution_fixture, mode, inline):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        await _prepare(s)
        rows = [f"c{i},{i}\n" for i in range(1, 11)]
        request = "Use these ten rows:\ncolour,size\n" + "".join(rows)
        saved = "colour,size\n" + "".join(rows[:6])
        if inline:
            await _mode(s, mode)
            source = _connect("")[1]
            del source["blob_id"]
            source.update(plugin="csv", inline_blob=_create(saved)[1], options={"schema": _OBSERVED})
            await _turn(s, request, ("set_pipeline", {"pipeline": _pipeline(s.session_id, source)}))
            await _accept_proposals(s)
            [card] = await s.cards()
        else:
            _, card = await _bind(s, mode, "colours.csv", "text/csv", saved, {}, request=request)
        assert card["source_summary"] == "colours.csv: 6 rows"
        head = await s.app.state.session_service.get_current_state(s.session_id)
        assert head.sources["source"]["options"]["schema"] == _OBSERVED
        assert await _approve_and_run(s, card, saved) == [{"colour": f"c{i}", "size": str(i)} for i in range(1, 7)]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize(
    ("filename", "mime", "content", "options", "expected"),
    [
        ("first.csv", "text/csv", _ROWS, {}, 2),
        ("raw.csv", "text/csv", "red,1\nblue,2\npink,3\n", {"columns": ["colour", "size"]}, 3),
        ("notes.csv", "text/csv", "Title\nVersion\n" + _ROWS, {"skip_rows": 2}, 2),
        ("quoted.csv", "text/csv", 'colour,size\n"light\nred",1\nblue,2\n', {}, 2),
        ("blank.csv", "text/csv", _ROWS + "\n\n", {}, 2),
        ("semi.csv", "text/csv", 'colour;size\n"light;\nred";1\nblue;2\n', {"delimiter": ";"}, 2),
        ("one.csv", "text/csv", "colour,size\nred,1\n", {}, 1),
        ("list.json", "application/json", '[{"colour":"red"},{"colour":"blue"}]', {}, 2),
        ("nested.json", "application/json", '{"rows":[{"colour":"red"},{"colour":"blue"}]}', {"data_key": "rows"}, 2),
        ("lines.jsonl", "application/x-jsonlines", '{"colour":"p\u2028q"}\n{"colour":"blue"}\n\n', {}, 2),
        ("notes.txt", "text/plain", "one\ntwo\n\nfour\n", {"column": "line"}, 3),
    ],
)
async def test_source_card_matches_run(tmp_path, monkeypatch, execution_fixture, mode, filename, mime, content, options, expected):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        await _prepare(s)
        _, card = await _bind(s, mode, filename, mime, content, options)
        assert card["source_summary"] == f"{filename}: {expected} {'row' if expected == 1 else 'rows'}"
        assert (await s.client.post(f"{s.url}/execute")).status_code == 422
        result = await _approve_and_run(s, card, content)
        assert len(result) == expected
        if filename == "semi.csv":
            assert result[0] == {"colour": "light;\nred", "size": "1"}


@pytest.mark.parametrize(
    ("plugin", "content", "options", "label"),
    [
        ("csv", "a,b\n1,2\n3\n5,6\n", {}, "3 rows"),
        ("csv", "a,b\n1,2\n3,x\n5,6\n", {"schema": {"mode": "fixed", "fields": ["a: int", "b: int"]}}, "3 rows"),
        ("csv", "a,b\n1\f,2\u2028x\n3,4\n", {}, "2 rows"),
        ("csv", "a,b\n", {}, "0 rows"),
        ("csv", 'a,b\n1,2\n3,"4\n5,6\n', {}, "rows couldn't be counted"),
        ("json", '{"a":1}', {}, "rows couldn't be counted"),
        ("json", '{"a":1}\n{"a":\n{"a":3}\n', {"format": "jsonl"}, "3 rows"),
    ],
)
def test_card_counts_rejected_rows_but_never_a_partial_read(tmp_path: Path, plugin, content, options, label):
    path = tmp_path / f"b_rows.{plugin}"
    path.write_text(content)
    bound = {"schema": _OBSERVED, "path": str(path), "blob_ref": "b", "mode": "bind_source", **options}
    source = SourceSpec(plugin, "rows", bound, "discard")
    assert source_card_summary(source, content) == f"rows.{plugin}: {label}"


@pytest.mark.parametrize(
    ("plugin", "reading", "other"),
    [
        ("csv", {"encoding", "delimiter", "skip_rows", "columns"}, {"field_mapping", "snapshot_for_resume"}),
        ("json", {"encoding", "format", "data_key"}, {"field_mapping", "snapshot_for_resume"}),
        ("text", {"encoding", "strip_whitespace", "skip_blank_lines"}, {"column"}),
    ],
)
def test_every_reader_option_has_a_review_decision(plugin, reading, other):
    fields = set(FILE_READERS[plugin].config_model.model_fields)
    assert fields == reading | other | {"path", "schema_config", "on_validation_failure"}
    assert fields & READ_SETTINGS == reading


@pytest.mark.parametrize(
    ("plugin", "filename", "defaults", "change"),
    [
        ("csv", "rows.csv", {"skip_rows": "0", "delimiter": ",", "encoding": "UTF8"}, {"encoding": "latin-1"}),
        ("json", "rows.json", {"format": "json"}, {"format": "jsonl"}),
        ("json", "rows.jsonl", {"format": "jsonl"}, {"format": "json"}),
        ("text", "lines.txt", {"strip_whitespace": True, "skip_blank_lines": True}, {"strip_whitespace": False}),
    ],
)
def test_reader_resolves_defaults(tmp_path, plugin, filename, defaults, change):
    def settings(options):
        config = {"path": str(tmp_path / filename), "schema": _OBSERVED, **options}
        if plugin == "text":
            config["column"] = "line"
        return source_read_settings(SourceSpec(plugin, "rows", config, "discard"))

    assert settings({}) == settings(defaults)
    assert settings({}) != settings(change)


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False], ids=["approved", "open"])
@pytest.mark.parametrize(
    "edit",
    [{"delimiter": "ab"}, {"encoding": "no-such-encoding"}, {"skip_rows": "many"}, {"columns": []}, {"skip_rows": -1}],
    ids=["delimiter", "encoding", "word-for-number", "no-columns", "negative"],
)
async def test_a_wrong_reader_setting_is_refused_and_the_card_stays(tmp_path, monkeypatch, execution_fixture, approved, edit):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        await _prepare(s)
        _, card = await _bind(s, "auto_commit", "six.csv", "text/csv", _SIX, {}, request="Invent six colours.")
        if approved:
            accepted = await s.client.post(f"{s.url}/interpretations/{card['id']}/resolve", json={"choice": "accepted_as_drafted"})
            assert accepted.status_code == 200, accepted.text
        before = await s.app.state.session_service.get_current_state(s.session_id)
        [reply, *_] = await _turn(s, "Update the file settings.", ("patch_source_options", {"patch": edit}))
        assert not reply["success"]
        after = await s.app.state.session_service.get_current_state(s.session_id)
        assert after.sources == before.sources
        assert [c["id"] for c in await s.cards()] == ([] if approved else [card["id"]])


_SIX = "colour,size\n" + "".join(f"c{i},{i}\n" for i in range(1, 7))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize("tool", ["patch_source_options", "set_source_from_blob"])
@pytest.mark.parametrize("approved", [True, False], ids=["approved", "open"])
@pytest.mark.parametrize(
    ("filename", "mime", "content", "initial", "edit", "before", "after", "changed"),
    [
        ("six.csv", "text/csv", _SIX, {}, {"columns": ["colour", "size"], "skip_rows": 3}, 6, 4, True),
        ("six.csv", "text/csv", _SIX, {}, {"skip_rows": 3}, 6, 3, True),
        ("six.csv", "text/csv", _SIX, {}, {"columns": ["colour", "size"]}, 6, 7, True),
        ("six.csv", "text/csv", _SIX, {}, {"delimiter": ";"}, 6, 6, True),
        ("six.csv", "text/csv", _SIX, {}, {"skip_rows": 0, "delimiter": ","}, 6, 6, False),
        ("six.csv", "text/csv", _SIX, {}, {"schema": _OBSERVED}, 6, 6, False),
        ("rows.json", "application/json", '{"a":[{"n":1},{"n":2}],"b":[{"n":3}]}', {"data_key": "a"}, {"data_key": "b"}, 2, 1, True),
        ("lines.txt", "text/plain", "one\n\ntwo\n", {"column": "line"}, {"skip_blank_lines": False}, 2, 3, True),
    ],
    ids=["columns-and-skip", "skip", "header-as-row", "delimiter", "explicit-defaults", "same-schema", "json-key", "blank-lines"],
)
async def test_approval_covers_reader_settings(
    tmp_path, monkeypatch, execution_fixture, mode, tool, approved, filename, mime, content, initial, edit, before, after, changed
):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        await _prepare(s)
        request = "Invent six colours." if mime == "text/csv" else None
        blob, card = await _bind(s, mode, filename, mime, content, initial, request=request)
        assert card["source_summary"] == f"{filename}: {before} rows"
        if approved:
            accepted = await s.client.post(f"{s.url}/interpretations/{card['id']}/resolve", json={"choice": "accepted_as_drafted"})
            assert accepted.status_code == 200, accepted.text
            await _ready(s)
        if tool == "patch_source_options":
            args = {"patch": edit}
        else:
            args = _connect(blob)[1]
            args["options"] = {"schema": _OBSERVED, **initial, **edit}
        [reply, *_] = await _turn(s, "Update the file settings.", (tool, args))
        assert reply["success"], reply
        await _accept_proposals(s)
        if approved and not changed:
            await _ready(s)
            head = await s.app.state.session_service.get_current_state(s.session_id)
            assert head.sources["source"]["options"]["source_authoring"]["review_event_id"] == card["id"]
            return
        [current] = await s.cards()
        assert (current["id"] != card["id"]) == approved
        head = await s.app.state.session_service.get_current_state(s.session_id)
        authoring = head.sources["source"]["options"]["source_authoring"]
        assert (authoring["review_event_id"], authoring["resolved_kind"]) == (None, None)
        assert current["source_summary"] == f"{filename}: {after} {'row' if after == 1 else 'rows'}"
        assert (await s.client.post(f"{s.url}/execute")).status_code == 422
        if tool == "patch_source_options" and edit in ({"delimiter": ";"}, {"skip_rows": 3}):
            # These edits change the header, and the patch keeps the column contract of the old one.
            # The card is what this test is about; a run would reject the rows.
            accepted = await s.client.post(f"{s.url}/interpretations/{current['id']}/resolve", json={"choice": "accepted_as_drafted"})
            assert accepted.status_code == 200, accepted.text
            assert await s.cards() == []
        else:
            assert len(await _approve_and_run(s, current, content)) == after
