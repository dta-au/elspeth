"""The plan rules for added sources, lists of files and named session files, and the battery's use of them.

Each rule is shown passing on the change it asks for and failing on each near
miss, so a rule that stops looking at a field goes red here.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from scripts.staging import composer_edit_battery as battery
from scripts.staging import edit_plan
from scripts.staging.opslib import OperationFailed, UsageError

from tests.unit.scripts.staging.fake_deployment import Blob, FakeDeployment
from tests.unit.scripts.staging.test_composer_edit_battery import (
    PLAN_EDITS,
    SESSION,
    FakeComposer,
    baseline,
    make,
    plan_file,
    saved,
    writes,
)

type State = dict[str, Any]


@pytest.fixture(autouse=True)
def _password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BATTERY_PASSWORD", "pw")


NEW_SOURCE: State = {
    "new_source": "battery_orders",
    "fields": {"plugin": "csv", "on_success": "out", "on_validation_failure": "discard"},
    "options": {"blob_id": {"equals": "file-a"}},
    "option_keys": ["blob_id", "schema"],
}


def with_source(**fields: Any) -> State:
    state = baseline()
    source = {"plugin": "csv", "on_success": "out", "options": {"blob_id": "file-a", "schema": {"mode": "observed"}}}
    state["sources"]["battery_orders"] = {**source, "on_validation_failure": "discard", **fields}
    return state


def findings(
    expect: list[State], after: State, *, files: edit_plan.FileContext | None = None, texts: dict[str, str] | None = None
) -> list[str]:
    before_view, after_view = edit_plan.graph_view(baseline()), edit_plan.graph_view(after)

    def read_text(marker: Any) -> str:
        assert texts is not None
        return texts[marker["blob_ref"]]

    found, covered = edit_plan.check_expectations(
        {"id": "x", "expect": expect, "may_change": [], "edges_touching": []}, before_view, after_view, before_view, read_text, files=files
    )
    return found + edit_plan.classify_changes(before_view, after_view, covered).unrelated


def context(*rows: tuple[str, str, str]) -> edit_plan.FileContext:
    """The session's files as ``(id, name, creator)``; a user's file is one the battery attached."""
    listing = {file_id: {"filename": name, "created_by": by, "creation_modality": "verbatim"} for file_id, name, by in rows}
    return edit_plan.FileContext(uploads={name: file_id for file_id, name, by in rows if by == "user"}, listing=listing)


# ── new_source ─────────────────────────────────────────────────────────────


def test_a_new_source_is_checked_field_by_field() -> None:
    wrong = ["expect[0]:new_source:/sources/battery_orders"]
    assert findings([NEW_SOURCE], with_source()) == []
    assert findings([NEW_SOURCE], baseline()) == wrong
    assert findings([NEW_SOURCE], with_source(plugin="json")) == wrong
    assert findings([NEW_SOURCE], with_source(on_success="c0")) == wrong
    assert findings([NEW_SOURCE], with_source(on_validation_failure="out")) == wrong
    assert findings([NEW_SOURCE], with_source(options={"blob_id": "file-b"})) == wrong
    assert findings([NEW_SOURCE], with_source(options={"blob_id": "file-a", "skip_rows": 1})) == wrong
    assert findings([NEW_SOURCE], with_source(description="Made by the Composer.")) == []


def test_a_new_source_covers_itself_and_no_other_source() -> None:
    after = with_source()
    after["sources"]["rows"]["options"] = {"skip_rows": 1}
    assert findings([NEW_SOURCE], after) == ["/sources/rows/options/skip_rows"]


# ── bound_files ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("held", "passes"),
    [
        (["a", "b"], True),
        (["b", "a"], True),
        (["a"], False),
        (["a", "b", "c"], False),
        (["a", "a"], False),
        (["a", "b", "b"], False),
        (["a", "c"], False),
    ],
)
def test_bound_files_wants_exactly_the_named_attachments_in_any_order(held: list[str], passes: bool) -> None:
    files = context(("a", "notes_a.txt", "user"), ("b", "notes_b.txt", "user"), ("c", "notes_c.txt", "user"))
    after = baseline()
    after["sources"]["rows"]["options"]["blobs"] = [{"blob_id": file_id} for file_id in held]
    expectation = {"bound_files": "/sources/rows/options/blobs", "names": ["notes_a.txt", "notes_b.txt"]}
    assert (findings([expectation], after, files=files) == []) is passes


# ── session_file, no_session_file ──────────────────────────────────────────

TONE: State = {"session_file": "battery_tone.txt", "content": "Write plainly."}


@pytest.mark.parametrize(
    ("rows", "text", "passes"),
    [
        ([("t", "battery_tone.txt", "assistant")], "Write plainly.\n", True),
        ([("t", "battery_tone.txt", "assistant")], "Write plainly!", False),
        ([("t", "battery_tone.txt", "assistant")], " Write plainly.", False),
        ([("t", "battery_tone.txt", "user")], "Write plainly.", False),
        ([("t", "other.txt", "assistant")], "Write plainly.", False),
        ([("t", "battery_tone.txt", "assistant"), ("u", "battery_tone.txt", "assistant")], "Write plainly.", False),
    ],
)
def test_a_session_file_is_one_file_the_assistant_wrote_with_the_asked_text(rows: list[Any], text: str, passes: bool) -> None:
    found = findings([TONE], baseline(), files=context(*rows), texts={row[0]: text for row in rows})
    assert (found == []) is passes


def test_no_session_file_fails_while_a_file_of_the_name_is_left() -> None:
    expectation = {"no_session_file": "battery_tone.txt"}
    assert findings([expectation], baseline(), files=context(("a", "notes_a.txt", "user"))) == []
    left = context(("t", "battery_tone.txt", "assistant"))
    assert findings([expectation], baseline(), files=left) == ["expect[0]:no_session_file:battery_tone.txt"]


@pytest.mark.parametrize(
    "expectation",
    [
        {"new_source": "s", "fields": {"plugin": "csv"}, "option_keys": []},
        {"new_source": "s", "fields": {"on_success": "out"}, "option_keys": []},
        {"bound_files": "/sources/rows/options/blobs"},
        {"bound_files": "/sources/rows/options/blobs", "names": []},
        {"bound_files": "/sources/rows/options/blobs", "names": ["../notes.txt"]},
        {"session_file": "battery_tone.txt"},
        {"session_file": "../tone.txt", "content": "x"},
        {"no_session_file": "battery_tone.txt", "content": "x"},
    ],
)
def test_a_malformed_rule_is_refused_when_the_plan_loads(tmp_path: Path, expectation: State) -> None:
    edit = {"id": "x", "message": "m", "expect": [expectation], "tools_any": ["set_source"]}
    with pytest.raises(UsageError):
        edit_plan.load_plan(plan_file(tmp_path, [edit]))


# ── a turn about one session file changes no other ─────────────────────────


def test_a_file_added_changed_or_deleted_beside_the_named_one_is_a_finding() -> None:
    before = {"a": ["notes.txt", "1"], "t": ["battery_tone.txt", "1"]}
    names = {"battery_tone.txt"}
    assert battery.other_file_findings(before, {"a": ["notes.txt", "1"], "t": ["battery_tone.txt", "2"]}, names) == []
    assert battery.other_file_findings(before, {"a": ["notes.txt", "1"]}, names) == []
    assert battery.other_file_findings(before, {**before, "n": ["extra.txt", "1"]}, names) == ["other_file_changed:n"]
    assert battery.other_file_findings(before, {**before, "a": ["notes.txt", "2"]}, names) == ["other_file_changed:a"]
    assert battery.other_file_findings(before, {"t": before["t"]}, names) == ["other_file_changed:a"]
    # A file renamed to the asked name was another file before the turn.
    assert battery.other_file_findings(before, {**before, "a": ["battery_tone.txt", "1"]}, names) == ["other_file_changed:a"]


@pytest.mark.parametrize(("also_deleted", "expected"), [((), []), (("notes.txt",), ["other_file_changed:kept"])])
def test_the_battery_reads_the_files_before_and_after_a_named_file_turn(
    tmp_path: Path, also_deleted: tuple[str, ...], expected: list[str]
) -> None:
    edit = {
        "id": "delete-file",
        "message": "Delete the files " + ", ".join(("battery_tone.txt", *also_deleted)) + " from this session.",
        "expect": [{"no_session_file": "battery_tone.txt"}],
        "tools_any": ["delete_blob"],
    }
    run, fake, _ = make(tmp_path, edits=[edit])
    fake.sessions[SESSION].blobs.update(
        tone=Blob(id="tone", filename="battery_tone.txt", data=b"x", created_by="assistant"),
        kept=Blob(id="kept", filename="notes.txt", data=b"y"),
    )
    run.run()
    result = saved(run)["results"][0]
    assert result["findings"] == expected
    assert result["passed"] is (not expected)


# ── plugins the server must offer ──────────────────────────────────────────


def test_plugins_needed_come_from_the_edits_that_will_be_sent() -> None:
    passthrough = {"new_node": "battery_a", "fields": {"plugin": "passthrough"}, "option_keys": []}
    queue = {"new_node": "battery_all", "fields": {"node_type": "queue"}, "option_keys": []}
    database = {"new_output": "battery_db", "fields": {"plugin": "database"}, "option_keys": []}
    edits = [
        {"applicable": True, "expect": [passthrough, queue, NEW_SOURCE]},
        {"applicable": False, "expect": [database]},
    ]
    assert edit_plan.plugins_needed(edits) == ["source:csv", "transform:passthrough"]


def test_a_server_that_lacks_a_plugin_is_refused_with_nothing_sent_or_saved(tmp_path: Path) -> None:
    run, fake, composer = make(tmp_path)
    fake.available_plugin_ids = ("transform:truncate",)
    with pytest.raises(OperationFailed, match=r"does not offer: transform:passthrough\..*ELSPETH_WEB__PLUGIN_ALLOWLIST"):
        run.run()
    assert composer.messages == []
    assert writes(fake) == []
    assert run.store.read(run.name) is None


def test_a_plan_that_adds_nothing_does_not_read_the_plugin_policy(tmp_path: Path) -> None:
    run, fake, _ = make(tmp_path, edits=PLAN_EDITS[:1])
    run.run()
    assert "/api/catalog/policy" not in {path for _, path, _ in fake.requests}


# ── cleanup of a side branch ───────────────────────────────────────────────


def side_branch() -> State:
    """The starting graph with a leftover branch: source, queue and step into an output of its own."""
    state = with_source(on_success="battery_all")
    queue = {"id": "battery_all", "node_type": "queue", "plugin": None, "input": "battery_all", "on_success": None}
    step = {"id": "battery_trim", "node_type": "transform", "plugin": "truncate", "input": "battery_all", "on_success": "battery_out"}
    state["nodes"] += [{**item, "on_error": None, "options": {}, "description": None} for item in (queue, step)]
    state["outputs"].append({"name": "battery_out", "plugin": "json", "options": {}, "on_write_failure": "discard"})
    return state


class BranchComposer(FakeComposer):
    """Also carries out the cleanup turn that removes a branch, leaving ``keep`` in place."""

    keep = ""

    def __call__(self, state: State, message: str) -> Any:
        if not message.startswith("Remove the source "):
            return super().__call__(state, message)
        named = {word.strip(".,") for word in message.split() if word.startswith("battery_")} - {self.keep}

        def remove(target: State) -> None:
            target["sources"] = {name: item for name, item in target["sources"].items() if name not in named}
            target["nodes"] = [item for item in target["nodes"] if item["id"] not in named]
            target["outputs"] = [item for item in target["outputs"] if item["name"] not in named]

        self.skip, self.extra = {self.turn + 1}, {self.turn + 1: remove}
        self.tool_override = {self.turn + 1: ("clear_source", "applied")}
        turn = super().__call__(state, "Rename the pipeline")
        self.messages[-1] = message
        return turn


def cleaned(tmp_path: Path, state: State, keep: str = "") -> tuple[int, FakeDeployment, BranchComposer]:
    composer = BranchComposer()
    composer.keep = keep
    run, fake, _ = make(tmp_path, composer, state=state)
    return battery.cleanup(run), fake, composer


def test_cleanup_removes_a_leftover_source_with_everything_only_it_feeds_in_one_turn(tmp_path: Path) -> None:
    code, fake, composer = cleaned(tmp_path, side_branch())
    assert composer.messages == [
        "Remove the source battery_orders, the step battery_all, the step battery_trim, the output battery_out. Change nothing else."
    ]
    left = fake.sessions[SESSION].state
    assert edit_plan.graph_view(left) == edit_plan.graph_view({**baseline(), "id": left["id"]})
    assert code == 0


def test_cleanup_fails_when_part_of_the_branch_is_left(tmp_path: Path) -> None:
    code, _, composer = cleaned(tmp_path, side_branch(), keep="battery_trim")
    assert code == 1
    assert len(composer.messages) == 1


def test_an_output_the_main_line_also_feeds_is_not_part_of_the_branch(tmp_path: Path) -> None:
    state = copy.deepcopy(side_branch())
    state["nodes"][0]["on_error"] = "battery_out"
    _, _, composer = cleaned(tmp_path, state)
    assert composer.messages[0] == "Remove the source battery_orders, the step battery_all, the step battery_trim. Change nothing else."
    assert composer.messages[1].startswith("Remove the output battery_out;")
