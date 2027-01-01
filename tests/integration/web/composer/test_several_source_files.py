"""One review per list of files saved by the Composer."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from elspeth.contracts.freeze import deep_thaw
from elspeth.plugins.sources.blob_rows import BlobRowsSource
from elspeth.web.composer.tools.sources import WrittenFile, _written_files_draft
from elspeth.web.sessions.models import runs_table
from tests.helpers import execution_custody
from tests.integration.web.composer.test_approved_source_file import _approve, _ready, _turn
from tests.integration.web.composer.test_review_card_text import _accept_proposals, _approve_and_run, _mode
from tests.integration.web.composer.test_source_questions_survive_model_rewrites import _pipeline, _Session, _session

execution_fixture = execution_custody.execution_fixture
_HEADER = "colour,size\n"
_TEN = [f"colour{n},{n}\n" for n in range(1, 11)]
_FULL = _HEADER + "".join(_TEN)
_CUT = _HEADER + "".join(_TEN[:6])
_SECOND = "colour,size\nviolet,small\nyellow,large\n"
_EXPAND = {
    "id": "needs_fields",
    "node_type": "transform",
    "plugin": "blob_csv_expand",
    "input": "rows",
    "on_success": "main",
    "on_error": "discard",
    "options": {"blob_ref_field": "blob_ref", "schema": {"mode": "observed"}},
}


def _bind_files(ids, **extra):
    return "set_source_from_blobs", {"blob_ids": ids, "on_success": "rows", "on_validation_failure": "discard", **extra}


async def _save_pair(s, first=_CUT, *, mime="text/csv"):
    s.app.state.execution_service._blob_service = s.app.state.blob_service
    await s.answer_source_card()
    [step, *_] = await _turn(s, "Read the rows.", ("upsert_node", _EXPAND))
    assert step["success"], step
    ext = "txt" if mime == "text/plain" else "csv"
    made = await _turn(
        s,
        f"Use these two files.\n{_FULL}\n{_SECOND}",
        *[
            ("create_blob", {"filename": f"{name}.{ext}", "mime_type": mime, "content": content})
            for name, content in (("first", first), ("second", _SECOND))
        ],
    )
    return [reply["data"]["blob_id"] for reply in made]


async def _blocked(s, *, validate=True):
    if validate:
        result = await s.client.post(f"{s.url}/validate")
        assert result.status_code == 200 and not result.json()["readiness"]["execution_ready"], result.text
    response = await s.client.post(f"{s.url}/execute")
    assert response.status_code == 422, response.text
    with s.app.state.session_engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(runs_table)) == 0


def _draft(first=_CUT, lines=7):
    return (
        f"2 files, {lines + 3} lines in total\nfirst.csv: {lines} lines with content, header included if there is one\n"
        f"second.csv: 3 lines with content, header included if there is one\n\n--- first.csv ---\n{first}\n\n--- second.csv ---\n{_SECOND}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize(
    ("first", "lines"), [(_FULL, 11), (_CUT, 7), (_FULL.replace("colour3,3", "colour3,4"), 11)], ids=["all", "six", "edited"]
)
async def test_list_approval_runs_the_saved_rows(tmp_path, monkeypatch, execution_fixture, mode, first, lines):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        ids = await _save_pair(s, first)
        await _mode(s, mode)
        await _turn(s, "Connect both.", _bind_files(ids))
        await _accept_proposals(s)
        [card] = await s.cards()
        assert card["kind"] == "invented_source"
        await _blocked(s)
        output = await _approve_and_run(s, card, _draft(first, lines))
        assert len(output) == lines + 3 - 2
        assert [(r["colour"], r["size"]) for r in output] == [
            tuple(row.split(",")) for data in (first, _SECOND) for row in data.splitlines()[1:]
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "way",
    [
        "validate",
        "direct",
        "null rows",
        "empty rows",
        "null author",
        "replace list",
        "set source",
        "pipeline",
        "bare pipeline",
        "bind",
        "empty options",
        "rename",
    ],
)
async def test_pending_list_blocks_execution(tmp_path, monkeypatch, execution_fixture, way):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        ids = await _save_pair(s)
        assert (await _turn(s, "Connect.", _bind_files(ids)))[0]["success"]
        head = await s.app.state.session_service.get_current_state(s.session_id)
        options = deep_thaw(head.sources["source"]["options"])
        source = {"plugin": "blob_rows", "on_success": "rows", "on_validation_failure": "discard", "options": options}
        pipeline = _pipeline(s.session_id, source)
        pipeline["nodes"] = [_EXPAND]
        bare = {"blobs": options["blobs"], "schema": {"mode": "observed"}}
        calls = {
            "null rows": ("patch_source_options", {"patch": {"interpretation_requirements": None}}),
            "empty rows": ("patch_source_options", {"patch": {"interpretation_requirements": []}}),
            "null author": ("patch_source_options", {"patch": {"source_authoring": None}}),
            "replace list": ("patch_source_options", {"patch": {"blobs": options["blobs"][:1]}}),
            "set source": ("set_source", source),
            "pipeline": ("set_pipeline", {"pipeline": pipeline}),
            "bare pipeline": ("set_pipeline", {"pipeline": {**pipeline, "source": {**source, "options": bare}}}),
            "bind": _bind_files(ids),
            "empty options": _bind_files(ids, options={}),
            "rename": _bind_files(ids, source_name="other"),
        }
        if way in calls:
            await _turn(s, "Update the source.", calls[way])
        assert _draft() in [card["llm_draft"] for card in await s.cards()]
        await _blocked(s, validate=way != "direct")


@pytest.mark.asyncio
async def test_review_follows_the_whole_ordered_binding(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, upload):
        ids = await _save_pair(s)
        assert (await _turn(s, "Connect.", _bind_files(ids)))[0]["success"]
        [first] = await s.cards()
        await _approve(s, _draft())
        for call in [_bind_files(ids), ("patch_source_options", {"patch": {"schema": {"mode": "observed"}}})]:
            assert (await _turn(s, "Keep the same files.", call))[0]["success"]
            assert await s.cards() == []
        assert (await _turn(s, "Add my upload.", _bind_files([*ids, upload])))[0]["success"]
        [again] = await s.cards()
        assert again["id"] != first["id"] and again["llm_draft"] == _draft()
        await _blocked(s)
        assert (await _turn(s, "Use only my upload.", _bind_files([upload])))[0]["success"]
        assert await s.cards() == []
        await _ready(s)


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [False, True])
async def test_copy_keeps_list_approval_state(tmp_path, monkeypatch, execution_fixture, approved):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        ids = await _save_pair(s)
        await _turn(s, "Bind both.", _bind_files(ids))
        if approved:
            await _approve(s, _draft())
        await _turn(s, "Which colours are there?")
        messages = await s.app.state.session_service.get_messages(s.session_id, limit=None)
        point = [m for m in messages if m.role == "user"][-1]
        fork = await s.client.post(
            f"{s.url}/fork", json={"operation_id": str(uuid4()), "from_message_id": str(point.id), "new_message_content": "Go on here"}
        )
        assert fork.status_code == 201, fork.text
        copy = _Session(s.app, s.client, UUID(fork.json()["session_id"]), s.provider)
        if approved:
            await _ready(copy)
        else:
            [card] = await copy.cards()
            assert card["llm_draft"] == _draft()
            await _blocked(copy)


@pytest.mark.asyncio
async def test_text_files_are_reviewed_together(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        ids = await _save_pair(s, mime="text/plain")
        await _turn(s, "Bind the texts.", _bind_files(ids))
        [card] = await s.cards()
        assert (
            card["llm_draft"]
            == f"2 files, 10 lines in total\nfirst.txt: 7 lines\nsecond.txt: 3 lines\n\n--- first.txt ---\n{_CUT}\n\n--- second.txt ---\n{_SECOND}"
        )
        await _blocked(s)


def test_only_the_file_list_controls_blob_rows_reading():
    assert set(BlobRowsSource.config_model.model_fields) == {"blobs", "schema_config", "on_validation_failure"}


@pytest.mark.parametrize(
    ("second", "heading"),
    [
        (None, "a.json: 2 rows"),
        (
            WrittenFile("b.jsonl", "application/x-jsonlines", '{"value":"x\u2028y"}\n{"value":2}\n'),
            "2 files, 4 rows in total\na.json: 2 rows\nb.jsonl: 2 rows",
        ),
        (WrittenFile("b.json", "application/json", "{}"), "a.json: 2 rows\nb.json: rows couldn't be counted"),
        (WrittenFile("b.txt", "text/plain", "a\r\n\r\nb\n"), "a.json: 2 rows\nb.txt: 3 lines"),
        (
            WrittenFile("b.csv", "text/csv", 'a,b\n"x\ny",z\n\n'),
            "a.json: 2 rows\nb.csv: 3 lines with content, header included if there is one",
        ),
    ],
)
def test_list_totals_require_multiple_counted_files_with_one_unit(second, heading):
    files = [WrittenFile("a.json", "application/json", '[{"value":1},{"value":2}]')]
    if second:
        files.append(second)
    assert _written_files_draft(files) == heading + "".join(f"\n\n--- {f.filename} ---\n{f.content}" for f in files)
