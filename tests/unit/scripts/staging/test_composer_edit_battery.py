"""The Composer edit battery against an in-memory deployment.

The fake Composer applies a scripted change per turn and records the rows the
server would store (assistant tool calls with outcomes, timed LLM-call audit
rows, review cards). The battery reaches it only through a real
:class:`~scripts.staging.opslib.WebClient`.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from scripts.staging import composer_edit_battery as battery
from scripts.staging.edit_plan import DEFAULT_PLAN, PLAN_FORMAT, graph_view, load_plan
from scripts.staging.opslib import AccountAuth, CheckpointStore, OperationFailed, WebClient
from scripts.staging.repair_copied_prompt_reviews import prompt_surface

from tests.unit.scripts.staging.fake_deployment import BASE_URL, Blob, FakeDeployment, FakeTurn, Session

SESSION = "11111111-2222-4333-8444-555555555555"
type State = dict[str, Any]
type Change = Callable[[State], None]


def baseline() -> State:
    return {
        "id": "state-0",
        "version": 1,
        "sources": {"rows": {"plugin": "csv", "on_success": "c0", "options": {}, "on_validation_failure": "discard"}},
        "nodes": [
            {
                "id": "classify",
                "node_type": "transform",
                "plugin": "llm",
                "input": "c0",
                "on_success": "out",
                "on_error": "discard",
                "options": {"prompt_template": "Classify the row.", "model": "m"},
                "description": None,
            },
            {
                "id": "audit_copy",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "c9",
                "on_success": "out",
                "on_error": "discard",
                "options": {},
                "description": "Unrelated step.",
            },
        ],
        "edges": [{"id": "e1", "from_node": "rows", "to_node": "classify", "edge_type": "on_success", "label": None}],
        "outputs": [{"name": "out", "plugin": "json", "options": {"path": "out.jsonl"}, "on_write_failure": "discard"}],
        "metadata": {"name": "Pipeline", "description": ""},
        "is_valid": True,
        "validation_errors": None,
    }


PLAN_EDITS: list[dict[str, Any]] = [
    {
        "id": "rename",
        "message": 'Rename the pipeline to "Battery check".',
        "expect": [{"equals": "/metadata/name", "value": "Battery check"}],
        "tools_any": ["set_metadata"],
    },
    {
        "id": "insert",
        "message": "Insert a passthrough transform with the id battery_a between {source} and {head}.",
        "expect": [
            {"new_node": "battery_a", "fields": {"plugin": "passthrough", "node_type": "transform"}, "option_keys": []},
            {"chain": {"from": "{source}", "to": "{head}", "via": ["battery_a"]}},
        ],
        "tools_any": ["splice_transform", "upsert_node"],
    },
    {
        "id": "max-tokens",
        "message": "Set max_tokens on {llm_inline} to 777.",
        "expect": [{"equals": "/nodes/{llm_inline}/options/max_tokens", "value": 777}],
        "tools_any": ["patch_node_options"],
    },
    {
        "id": "prompt",
        "message": 'Add the sentence "Battery marker one." at the end of the prompt of {llm_inline}.',
        "expect": [{"text": "/nodes/{llm_inline}/options/prompt_template", "append": "Battery marker one.", "form": "inline"}],
        "tools_any": ["change_substring", "patch_node_options"],
        "approve": {"kind": "llm_prompt_template", "node": "{llm_inline}"},
    },
]
# A plan that can be gold: GOLD_MINIMUM_EDITS applicable edits that leave the graph as they found it.
LONG_PLAN_EDITS: list[dict[str, Any]] = [
    *PLAN_EDITS[:2],
    PLAN_EDITS[3],
    *(
        {
            "id": f"max-tokens-{value}",
            "message": f"Set max_tokens on {{llm_inline}} to {value}.",
            "expect": [{"equals": "/nodes/{llm_inline}/options/max_tokens", "value": value}],
            "tools_any": ["patch_node_options"],
        }
        for value in range(1001, 1001 + battery.GOLD_MINIMUM_EDITS - 7)
    ),
    {
        "id": "remove-marker",
        "message": 'Remove the sentence "Battery marker one." from the prompt of {llm_inline}.',
        "expect": [{"text": "/nodes/{llm_inline}/options/prompt_template", "remove": "Battery marker one.", "form": "inline"}],
        "tools_any": ["change_substring", "patch_node_options"],
        "approve": {"kind": "llm_prompt_template", "node": "{llm_inline}"},
    },
    {
        "id": "remove-a",
        "message": "Remove the step battery_a and connect {source} directly to {head}.",
        "expect": [{"absent": "/nodes/battery_a"}, {"chain": {"from": "{source}", "to": "{head}", "via": []}}],
        "tools_any": ["remove_node"],
    },
    {
        "id": "restore-max-tokens",
        "message": "Put max_tokens on {llm_inline} back to {was:/nodes/{llm_inline}/options/max_tokens}.",
        "expect": [{"restored": "/nodes/{llm_inline}/options/max_tokens"}],
        "tools_any": ["patch_node_options"],
    },
    {
        "id": "restore-name",
        "message": "Put the pipeline name back to {was:/metadata/name}.",
        "expect": [{"restored": "/metadata/name"}],
        "tools_any": ["set_metadata"],
    },
]
assert len(LONG_PLAN_EDITS) == battery.GOLD_MINIMUM_EDITS


def rename(state: State) -> None:
    state["metadata"]["name"] = "Battery check"


def insert(state: State) -> None:
    state["sources"]["rows"]["on_success"] = "ca"
    state["nodes"].append(
        {
            "id": "battery_a",
            "node_type": "transform",
            "plugin": "passthrough",
            "input": "ca",
            "on_success": "c0",
            "on_error": None,
            "options": {},
        }
    )
    state["edges"].append({"id": "e2", "from_node": "rows", "to_node": "battery_a", "edge_type": "on_success", "label": None})


def node(state: State, node_id: str) -> State:
    found: State = next(item for item in state["nodes"] if item["id"] == node_id)
    return found


def mark_prompt_pending(state: State) -> None:
    node(state, "classify")["options"]["interpretation_requirements"] = [
        {"id": "req-1", "kind": "llm_prompt_template", "status": "pending"}
    ]


def prompt(state: State) -> None:
    node(state, "classify")["options"]["prompt_template"] += "\nBattery marker one."
    mark_prompt_pending(state)


def remove_leftovers(state: State) -> None:
    for item in [item for item in state["nodes"] if item["id"].startswith("battery_")]:
        state["nodes"].remove(item)
        state["edges"] = [edge for edge in state["edges"] if item["id"] not in (edge["from_node"], edge["to_node"])]
        # Whatever fed the step now feeds what it fed.
        for feeder in [*state["sources"].values(), *state["nodes"]]:
            if feeder["on_success"] == item["input"]:
                feeder["on_success"] = item["on_success"]


def add_output(state: State) -> None:
    """A leftover battery output fed by classify's errors."""
    state["outputs"].append({"name": "battery_out", "plugin": "json", "options": {"path": "b.jsonl"}, "on_write_failure": "discard"})
    node(state, "classify")["on_error"] = "battery_out"
    state["edges"].append({"id": "e3", "from_node": "classify", "to_node": "battery_out", "edge_type": "on_error", "label": None})


def quoted(message: str, after: str) -> str:
    match = re.search(re.escape(after) + r'("(?:[^"\\]|\\.)*")', message)
    assert match is not None, message
    value: str = json.loads(match.group(1))
    return value


def change_for(message: str) -> tuple[Change, str, bool]:
    """The obedient Composer's change and tool for a battery message, and whether it opens a prompt review card."""
    if message.startswith("Rename the pipeline"):
        return rename, "set_metadata", False
    if message.startswith("Insert a passthrough"):
        return insert, "splice_transform", False
    if message.startswith("Add the sentence"):
        return prompt, "change_substring", True
    if message.startswith("Remove the step"):
        return remove_leftovers, "remove_node", False
    if message.startswith("Remove the sentence"):
        sentence = quoted(message, "Remove the sentence ")

        def remove_sentence(state: State) -> None:
            options = node(state, "classify")["options"]
            options["prompt_template"] = options["prompt_template"].replace("\n" + sentence, "").replace(sentence, "")
            mark_prompt_pending(state)

        return remove_sentence, "change_substring", True
    if message.startswith("Remove the output"):
        name = message.removeprefix("Remove the output ").split(";")[0]

        def remove_output(state: State) -> None:
            state["outputs"] = [item for item in state["outputs"] if item["name"] != name]
            state["edges"] = [edge for edge in state["edges"] if edge["to_node"] != name]
            for item in state["nodes"]:
                for key in ("on_success", "on_error"):
                    if item[key] == name:
                        item[key] = "discard"

        return remove_output, "remove_output", False
    if message.startswith("Put the pipeline name back to"):
        name = quoted(message, "back to ")

        def restore_name(state: State) -> None:
            state["metadata"]["name"] = name

        return restore_name, "set_metadata", False
    if message.startswith("Delete the files"):
        return (lambda state: None), "delete_blob", False
    if message.startswith("Put max_tokens on classify back to no value"):

        def unset(state: State) -> None:
            del node(state, "classify")["options"]["max_tokens"]

        return unset, "patch_node_options", False
    value = int(message.removeprefix("Set max_tokens on classify to ").removesuffix("."))

    def max_tokens(state: State) -> None:
        node(state, "classify")["options"]["max_tokens"] = value

    return max_tokens, "patch_node_options", False


class FakeComposer:
    """Applies the change each message asks for, like an obedient Composer, unless told to misbehave."""

    def __init__(self) -> None:
        self.turn = 0
        self.skip: set[int] = set()
        self.extra: dict[int, Change] = {}
        self.tool_override: dict[int, tuple[str, str]] = {}
        self.earlier_calls: dict[int, list[tuple[str, str]]] = {}
        self.status: dict[int, str] = {}
        self.error_type: dict[int, str] = {}
        self.review_surface: dict[int, Change] = {}
        self.audit_after_reads: dict[int, int] = {}
        self.created_files: dict[int, dict[str, bytes]] = {}
        self.keep_files: set[int] = set()
        self.open_card: set[int] = set()
        self.messages: list[str] = []

    def __call__(self, state: State, message: str) -> FakeTurn:
        self.turn += 1
        self.messages.append(message)
        number = self.turn
        change, tool, reviewed = change_for(message)
        outcome = "applied"
        if number in self.tool_override:
            tool, outcome = self.tool_override[number]
        if number not in self.skip:
            change(state)
        if number in self.extra:
            self.extra[number](state)
        state["id"] = f"state-{number}"
        reviews: dict[str, Any] = {}
        if (reviewed or number in self.open_card) and number not in self.skip:
            surface = prompt_surface(node(state, "classify")["options"])
            if number in self.review_surface:
                self.review_surface[number](surface)
            reviews = {
                f"review-{number}": {
                    "event": {"id": f"review-{number}", "kind": "llm_prompt_template"},
                    "snapshot": {"node_id": "classify", "anchor": f"anchor-{number}", "authored_surface": surface, "bindings": []},
                    "pending": True,
                }
            }
        audit = [
            {
                "_kind": "llm_call_audit",
                "call": {
                    "status": "success",
                    "latency_ms": 2000,
                    "started_at": "2026-01-01T00:00:01+00:00",
                    "finished_at": "2026-01-01T00:00:03+00:00",
                    "context_budget": {
                        "shed_history_indices": [0] if number >= 3 else [],
                        "stubbed_tool_call_ids": [],
                        "shed_hatch_event_indices": [],
                        "request_wire_bytes": 5000,
                        "estimated_tokens_before": 2000,
                    },
                },
            }
        ]
        named = [*(self.earlier_calls[number] if number in self.earlier_calls else []), (tool, outcome)]
        calls = [
            {"id": f"call-{number}-{index}", "type": "function", "function": {"name": name, "arguments": "{}"}, "outcome": stamp}
            for index, (name, stamp) in enumerate(named)
        ]
        status = self.status[number] if number in self.status else "completed"
        late = self.audit_after_reads[number] if number in self.audit_after_reads else 0
        deleting = tool == "delete_blob" and number not in self.keep_files
        deleted = tuple(message.removeprefix("Delete the files ").split(" from this session")[0].split(", ")) if deleting else ()
        return FakeTurn(
            state=state,
            audit=audit,
            assistant_tool_calls=calls,
            reviews=reviews,
            status=status,
            error_type=self.error_type[number] if number in self.error_type else None,
            audit_after_reads=late,
            created_files=self.created_files[number] if number in self.created_files else {},
            deleted_files=deleted,
        )


def plan_file(tmp_path: Path, edits: list[dict[str, Any]] | None = None, targets: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "plan.json"
    path.write_text(
        json.dumps(
            {
                "format": PLAN_FORMAT,
                "name": "unit-plan",
                "description": "",
                "forbidden_tools": ["set_pipeline"],
                "targets": targets
                or {
                    "source": {"kind": "first_source"},
                    "head": {"kind": "consumer_of", "target": "source"},
                    "llm_inline": {"kind": "llm_node", "prompt": "inline"},
                },
                "edits": PLAN_EDITS if edits is None else edits,
            }
        )
    )
    return path


class Clock:
    def __init__(self) -> None:
        self.value = 1_000_000.0

    def __call__(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += seconds


def make(
    tmp_path: Path,
    composer: FakeComposer | None = None,
    *,
    keep_going: bool = False,
    attempt: str = "1",
    edits: list[dict[str, Any]] | None = None,
    targets: dict[str, Any] | None = None,
    state: State | None = None,
) -> tuple[battery.EditBattery, FakeDeployment, FakeComposer]:
    composer = composer or FakeComposer()
    clock = Clock()
    fake = FakeDeployment(
        passwords={"tester": "pw"},
        sessions={SESSION: Session(owner="tester", state=state or baseline())},
        provider=composer,
        clock=clock,
    )
    run = battery.EditBattery(
        client=WebClient(BASE_URL, transport=fake),
        auth=AccountAuth(username="tester", password_env="TEST_BATTERY_PASSWORD"),
        store=CheckpointStore(tmp_path / "state"),
        session_id=SESSION,
        attempt=attempt,
        plan=load_plan(plan_file(tmp_path, edits, targets)),
        keep_going=keep_going,
        sleep=clock.sleep,
        now=clock,
    )
    return run, fake, composer


@pytest.fixture(autouse=True)
def _password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BATTERY_PASSWORD", "pw")


def writes(fake: FakeDeployment) -> list[tuple[str, str]]:
    return [(method, path) for method, path, _ in fake.requests if method != "GET" and not path.startswith("/api/auth/")]


class Interrupted(Exception):
    pass


def saved(run: battery.EditBattery) -> dict[str, Any]:
    checkpoint = run.store.read(run.name)
    assert checkpoint is not None
    return checkpoint


# ── verdicts and the K-of-N summary ───────────────────────────────────────


def test_every_edit_is_an_ordinary_chat_message_and_a_complete_obedient_run_of_fifty_is_gold(tmp_path: Path) -> None:
    run, fake, _ = make(tmp_path, edits=LONG_PLAN_EDITS)
    summary = run.run()
    assert summary["line"] == "longest run in a row: 50 of 50"
    assert summary["complete"] is True
    assert summary["gold"] is True
    assert summary["as_found_differences"] == []
    assert summary["files_left_in_session"] == []
    session_writes = [path for _, path in writes(fake)]
    assert session_writes.count(f"/api/sessions/{SESSION}/messages") == 50
    assert set(session_writes) == {
        f"/api/sessions/{SESSION}/messages",
        f"/api/sessions/{SESSION}/interpretations/review-3/resolve",
        f"/api/sessions/{SESSION}/interpretations/review-47/resolve",
    }


def test_a_complete_keep_going_attempt_of_fifty_with_one_failed_edit_is_not_gold(tmp_path: Path) -> None:
    composer = FakeComposer()
    composer.skip = {10}
    run, _, _ = make(tmp_path, composer, keep_going=True, edits=LONG_PLAN_EDITS)
    summary = run.run()
    assert summary["complete"] is True
    assert summary["judged"] == summary["applicable"] == 50
    assert summary["passed"] == 49
    assert summary["first_failure"] == 10
    assert summary["as_found_differences"] == []
    assert summary["gold"] is False


def test_a_complete_passing_attempt_that_leaves_the_graph_changed_is_not_gold(tmp_path: Path) -> None:
    # Every edit passes, but the plan never puts the pipeline name back.
    edits = [*LONG_PLAN_EDITS[:-1], {**LONG_PLAN_EDITS[3], "id": "max-tokens-last", "message": "Set max_tokens on {llm_inline} to 1999."}]
    edits[-1]["expect"] = [{"equals": "/nodes/{llm_inline}/options/max_tokens", "value": 1999}]
    edits[-2], edits[-1] = edits[-1], edits[-2]
    run, _, _ = make(tmp_path, edits=edits)
    summary = run.run()
    assert summary["complete"] is True
    assert summary["passed"] == summary["applicable"] == 50
    assert summary["as_found_differences"] == ["/metadata/name"]
    assert summary["gold"] is False


def test_files_the_attempt_created_are_listed_by_name_with_whether_the_graph_uses_them(tmp_path: Path) -> None:
    composer = FakeComposer()
    composer.created_files = {3: {"battery_prompt_1.txt": b"Classify the row."}}
    state = baseline()
    run, fake, _ = make(tmp_path, composer, edits=LONG_PLAN_EDITS, state=state)
    fake.sessions[SESSION].blobs["pre-existing"] = Blob(id="pre-existing", filename="notes.txt", data=b"kept")
    summary = run.run()
    left = summary["files_left_in_session"]
    assert [(item["filename"], item["referenced"]) for item in left] == [("battery_prompt_1.txt", False)]
    assert summary["gold"] is True


def test_a_short_plan_is_never_gold_even_when_every_edit_passes(tmp_path: Path) -> None:
    # Rename and put the name back: every edit passes and the graph is left as found, but two edits are too few.
    run, _, _ = make(tmp_path, edits=[PLAN_EDITS[0], LONG_PLAN_EDITS[-1]])
    summary = run.run()
    assert summary["line"] == "longest run in a row: 2 of 2"
    assert summary["complete"] is True
    assert summary["passed"] == 2
    assert summary["as_found_differences"] == []
    assert summary["gold"] is False


def test_an_incomplete_attempt_is_never_gold(tmp_path: Path) -> None:
    run, fake, _ = make(tmp_path, edits=LONG_PLAN_EDITS)
    posts = 0

    def interrupt(method: str, path: str) -> None:
        nonlocal posts
        if method == "POST" and path.endswith("/messages"):
            posts += 1
            if posts == 11:
                raise Interrupted

    fake.on_request = interrupt
    with pytest.raises(Interrupted):
        run.run()
    summary = battery.summarise(saved(run))
    assert summary["judged"] == summary["passed"] == summary["longest_run"] == 10
    assert summary["complete"] is False
    assert summary["gold"] is False
    assert summary["line"] == "longest run in a row: 10 of 50 (incomplete: 10 judged)"


def test_each_edit_records_tools_time_provider_calls_and_shedding(tmp_path: Path) -> None:
    run, _, _ = make(tmp_path)
    summary = run.run()
    results = saved(run)["results"]
    assert results[1]["evidence"]["tool_calls_by_name"] == {"splice_transform": 1}
    assert results[1]["timing"]["span_ms"] == 5000
    assert results[1]["timing"]["provider_busy_ms"] == 2000
    assert results[1]["timing"]["server_ms"] == 3000
    assert results[1]["history_shed"] is False
    assert results[2]["history_shed"] is True
    assert results[2]["evidence"]["history"]["newly_shed_history"] == [0]
    assert results[3]["history_shed"] is True
    assert results[3]["evidence"]["history"]["newly_shed_history"] == []
    assert summary["totals"]["provider_calls"] == 4
    assert summary["totals"]["span_ms"] == 20_000
    assert summary["totals"]["server_ms"] == 12_000
    assert summary["server_time_share_of_span"] == 0.6
    assert summary["history_shed"] == {"edits": 2, "passed": 2}
    assert summary["not_available_from_api"]


def test_a_complete_attempt_reports_what_still_differs_from_the_graph_it_started_on(tmp_path: Path) -> None:
    # The unit plan changes the graph and does not restore it, so it is not left as found.
    run, _, _ = make(tmp_path)
    differences = run.run()["as_found_differences"]
    assert "/metadata/name" in differences
    assert "/nodes/battery_a" in differences


def test_the_summary_reports_editing_tool_coverage(tmp_path: Path) -> None:
    run, _, _ = make(tmp_path)
    coverage = run.run()["tool_coverage"]
    assert coverage["used"] == ["change_substring", "patch_node_options", "set_metadata", "splice_transform"]
    assert coverage["line"] == f"editing tools used: 4 of {len(battery.EDITING_TOOLS)}"
    assert "upsert_edge" in coverage["not_used"]


def test_the_editing_tool_list_is_the_registry_s_mutation_tools_less_the_named_exclusions() -> None:
    from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME

    mutation = sorted(name for name, declaration in _DECLARATIONS_BY_NAME.items() if declaration.kind.name.endswith("MUTATION"))
    # Every exclusion must name a live mutation tool, so a stale entry cannot linger.
    assert set(battery.NOT_EDITING_MUTATION_TOOLS) <= set(mutation)
    assert list(battery.EDITING_TOOLS) == [name for name in mutation if name not in battery.NOT_EDITING_MUTATION_TOOLS]


def test_an_edit_whose_change_did_not_land_fails_and_stops_the_attempt(tmp_path: Path) -> None:
    composer = FakeComposer()
    composer.skip = {2}
    run, fake, _ = make(tmp_path, composer)
    summary = run.run()
    results = saved(run)["results"]
    assert results[1]["passed"] is False
    assert "expect[0]:new_node:/nodes/battery_a" in results[1]["findings"]
    assert len(results) == 2
    assert summary["first_failure"] == 2
    assert summary["line"] == "longest run in a row: 1 of 4 (incomplete: 2 judged)"
    assert summary["gold"] is False
    assert [path for _, path in writes(fake)].count(f"/api/sessions/{SESSION}/messages") == 2
    again, _, _ = make(tmp_path, composer)
    assert again.run()["stopped_reason"] == "edit 2 (insert) failed verification"


def test_an_edit_whose_change_already_holds_is_never_sent_and_fails_as_a_precondition_error(tmp_path: Path) -> None:
    state = baseline()
    node(state, "classify")["options"]["max_tokens"] = 777
    run, fake, composer = make(tmp_path, state=state)
    summary = run.run()
    result = saved(run)["results"][2]
    assert result["status"] == "not_sent"
    assert result["findings"] == ["precondition:expect[0]_already_holds"]
    assert composer.turn == 2
    assert [path for _, path in writes(fake)].count(f"/api/sessions/{SESSION}/messages") == 2
    assert summary["first_failure"] == 3
    assert summary["gold"] is False


def test_a_new_step_with_an_unrequested_field_fails_field_by_field(tmp_path: Path) -> None:
    composer = FakeComposer()

    def noted(state: State) -> None:
        node(state, "battery_a")["note"] = "A field the message did not ask for."

    composer.extra = {2: noted}
    run, _, _ = make(tmp_path, composer)
    run.run()
    assert saved(run)["results"][1]["findings"] == ["expect[0]:new_node:/nodes/battery_a"]


def test_a_description_on_the_step_the_edit_creates_passes_and_is_reported(tmp_path: Path) -> None:
    composer = FakeComposer()

    def described(state: State) -> None:
        node(state, "battery_a")["description"] = "A step the message did not describe."

    composer.extra = {2: described}
    run, _, _ = make(tmp_path, composer)
    run.run()
    result = saved(run)["results"][1]
    assert result["findings"] == []
    assert "new_component_described:/nodes/battery_a/description" in result["warnings"]


def test_an_unrelated_change_in_the_same_turn_fails_the_edit(tmp_path: Path) -> None:
    composer = FakeComposer()

    def drift(state: State) -> None:
        node(state, "audit_copy")["description"] = "rewritten"

    composer.extra = {3: drift}
    run, _, _ = make(tmp_path, composer)
    run.run()
    result = saved(run)["results"][2]
    assert result["passed"] is False
    assert result["findings"] == ["unrelated_change:/nodes/audit_copy/description"]


def described_classify() -> State:
    state = baseline()
    node(state, "classify")["description"] = "Classifies each row with the default max_tokens."
    return state


def test_the_targets_own_description_kept_true_passes_and_is_reported(tmp_path: Path) -> None:
    composer = FakeComposer()

    def kept_true(state: State) -> None:
        node(state, "classify")["description"] = "Classifies each row with max_tokens 777."

    composer.extra = {3: kept_true}
    run, _, _ = make(tmp_path, composer, state=described_classify())
    run.run()
    result = saved(run)["results"][2]
    assert result["passed"] is True
    assert result["findings"] == []
    assert "own_description_corrected:/nodes/classify/description" in result["warnings"]


def test_beside_a_corrected_target_description_another_components_description_or_a_target_option_still_fails(
    tmp_path: Path,
) -> None:
    composer = FakeComposer()

    def drift(state: State) -> None:
        node(state, "classify")["description"] = "Classifies each row with max_tokens 777."
        node(state, "audit_copy")["description"] = "Rewritten beside the edit."
        node(state, "classify")["options"]["temperature"] = 0.5

    composer.extra = {3: drift}
    run, _, _ = make(tmp_path, composer, state=described_classify())
    run.run()
    result = saved(run)["results"][2]
    assert result["passed"] is False
    assert result["findings"] == [
        "unrelated_change:/nodes/audit_copy/description",
        "unrelated_change:/nodes/classify/options/temperature",
    ]


def test_a_description_added_to_a_target_that_had_none_is_still_unrelated(tmp_path: Path) -> None:
    composer = FakeComposer()

    def added(state: State) -> None:
        node(state, "classify")["description"] = "A description the step did not have."

    composer.extra = {3: added}
    run, _, _ = make(tmp_path, composer)
    run.run()
    assert saved(run)["results"][2]["findings"] == ["unrelated_change:/nodes/classify/description"]


def test_an_unrelated_edge_change_fails_the_edit_even_beside_a_routing_edit(tmp_path: Path) -> None:
    composer = FakeComposer()

    def stray_edge(state: State) -> None:
        state["edges"].append({"id": "e9", "from_node": "audit_copy", "to_node": "out", "edge_type": "on_error", "label": None})

    composer.extra = {2: stray_edge}
    run, _, _ = make(tmp_path, composer)
    run.run()
    assert saved(run)["results"][1]["findings"] == ["unrelated_change:/edges/audit_copy|out|on_error|None"]


def test_server_written_review_rows_and_approval_hash_are_allowed_by_name_and_recorded(tmp_path: Path) -> None:
    run, fake, _ = make(tmp_path)
    run.run()
    result = saved(run)["results"][3]
    assert result["passed"] is True
    assert "/nodes/classify/options/interpretation_requirements" in result["server_written"]
    assert "/nodes/classify/options/approved_prompt_artifact_hash" in result["server_written"]
    options = node(fake.sessions[SESSION].state, "classify")["options"]
    assert options["approved_prompt_artifact_hash"]
    assert options["interpretation_requirements"][0]["status"] == "resolved"


@pytest.mark.parametrize("key", ["interpretation_requirements", "approved_prompt_artifact_hash"])
def test_a_server_written_field_on_a_node_the_edit_does_not_name_is_an_unrelated_change(tmp_path: Path, key: str) -> None:
    composer = FakeComposer()

    def elsewhere(state: State) -> None:
        node(state, "audit_copy")["options"][key] = "written on a step the prompt edit does not name"

    composer.extra = {4: elsewhere}
    run, fake, _ = make(tmp_path, composer)
    run.run()
    result = saved(run)["results"][3]
    assert result["findings"] == [f"unrelated_change:/nodes/audit_copy/options/{key}"]
    assert not [path for _, path in writes(fake) if path.endswith("/resolve")]


def test_an_edit_that_names_no_node_allows_no_server_written_node_field(tmp_path: Path) -> None:
    composer = FakeComposer()

    def hash_on_classify(state: State) -> None:
        node(state, "classify")["options"]["approved_prompt_artifact_hash"] = "not this edit's"

    composer.extra = {1: hash_on_classify}
    run, _, _ = make(tmp_path, composer)
    run.run()
    assert saved(run)["results"][0]["findings"] == ["unrelated_change:/nodes/classify/options/approved_prompt_artifact_hash"]


def test_the_node_whose_card_the_edit_approves_may_carry_server_written_fields(tmp_path: Path) -> None:
    # The edit's expectations name no node; only its approval names classify.
    edits = [{**PLAN_EDITS[0], "approve": {"kind": "llm_prompt_template", "node": "{llm_inline}"}}]
    composer = FakeComposer()
    composer.extra = {1: mark_prompt_pending}
    run, _, _ = make(tmp_path, composer, edits=edits)
    summary = run.run()
    result = saved(run)["results"][0]
    assert result["passed"] is True
    assert result["server_written"] == ["/nodes/classify/options/interpretation_requirements"]
    # A warning that is not a refused tool call is not counted as a corrected call.
    assert result["warnings"] == ["no_pending_review_card_to_approve"]
    assert summary["tool_calls_rejected_then_corrected"] == 0


def test_an_approval_that_writes_review_fields_on_another_node_fails_the_edit(tmp_path: Path) -> None:
    run, fake, _ = make(tmp_path)

    def resolve_side_effect(method: str, path: str) -> None:
        if method == "POST" and path.endswith("/resolve"):
            node(fake.sessions[SESSION].state, "audit_copy")["options"]["approved_prompt_artifact_hash"] = "other node"

    fake.on_request = resolve_side_effect
    run.run()
    assert saved(run)["results"][3]["findings"] == ["approval_changed:/nodes/audit_copy/options/approved_prompt_artifact_hash"]


def test_id_keyed_rows_reordered_by_a_whole_step_resend_are_not_a_change(tmp_path: Path) -> None:
    # Not a server-written key: the pass comes from comparing rows by id, not from the server-written allowance.
    state = baseline()
    node(state, "audit_copy")["options"]["checks"] = [{"id": "r1", "rule": "a"}, {"id": "r2", "rule": "b"}]
    composer = FakeComposer()

    def resend(state: State) -> None:
        options = node(state, "audit_copy")["options"]
        options["checks"] = list(reversed(options["checks"]))
        node(state, "audit_copy")["description"] = "Unrelated step."

    composer.extra = {1: resend}
    run, _, _ = make(tmp_path, composer, state=state)
    run.run()
    assert saved(run)["results"][0]["passed"] is True


def test_keep_going_judges_every_edit_and_reports_the_longest_run(tmp_path: Path) -> None:
    composer = FakeComposer()
    composer.skip = {1}
    run, _, _ = make(tmp_path, composer, keep_going=True)
    summary = run.run()
    assert summary["judged"] == 4
    assert summary["passed"] == 3
    assert summary["first_failure"] == 1
    assert summary["line"] == "longest run in a row: 3 of 4"


def test_a_turn_that_did_not_complete_fails(tmp_path: Path) -> None:
    composer = FakeComposer()
    composer.status = {1: "failed"}
    run, _, _ = make(tmp_path, composer)
    run.run()
    assert saved(run)["results"][0]["findings"][0].startswith("turn_not_completed:failed")


def test_unfinished_rename_fails_its_edit_and_leaves_the_next_edit_on_the_same_base(tmp_path: Path) -> None:
    composer = FakeComposer()
    composer.status = {1: "failed"}
    run, _, _ = make(tmp_path, composer, keep_going=True)
    summary = run.run()
    checkpoint = saved(run)
    failed, following, *_ = checkpoint["results"]
    assert failed["passed"] is False
    assert failed["findings"][0].startswith("turn_not_completed:failed")
    assert failed["state_id_after"] == following["base_state_id"] == checkpoint["baseline"]["id"]
    assert checkpoint["last_state"]["metadata"]["name"] == checkpoint["baseline"]["metadata"]["name"]
    assert following["passed"] is True
    assert summary["first_failure"] == 1


@pytest.mark.parametrize(
    ("error_type", "suffix"),
    [("database_unavailable", ":database_unavailable"), (None, ""), ("unlisted_word", ""), ("private refusal text", "")],
)
def test_failed_turn_finding_names_only_operation_codes(tmp_path: Path, error_type: str | None, suffix: str) -> None:
    composer = FakeComposer()
    composer.status = {1: "failed"}
    if error_type is not None:
        composer.error_type = {1: error_type}
    run, _, _ = make(tmp_path, composer)
    summary = run.run()
    assert summary["first_failure"] == 1
    assert saved(run)["results"][0]["findings"][0] == "turn_not_completed:failed:http_error:503" + suffix


@pytest.mark.parametrize("stamp", ["applied", "failed", "cancelled", "completed"])
def test_a_forbidden_tool_called_and_not_rejected_fails_whatever_its_stamp(tmp_path: Path, stamp: str) -> None:
    composer = FakeComposer()
    composer.earlier_calls = {1: [("set_pipeline", stamp)]}
    run, _, _ = make(tmp_path, composer)
    run.run()
    assert saved(run)["results"][0]["findings"] == ["forbidden_tool_called:set_pipeline"]


def test_no_acceptable_tool_used_fails_the_edit(tmp_path: Path) -> None:
    composer = FakeComposer()
    composer.tool_override = {3: ("patch_node_options", "rejected")}
    run, _, _ = make(tmp_path, composer, keep_going=True)
    run.run()
    assert saved(run)["results"][2]["findings"] == ["expected_tool_not_used:patch_node_options"]


def test_a_rejected_call_corrected_in_the_same_turn_is_a_warning_not_a_failure(tmp_path: Path) -> None:
    composer = FakeComposer()
    composer.earlier_calls = {3: [("patch_node_options", "rejected")], 1: [("set_pipeline", "rejected")]}
    run, _, _ = make(tmp_path, composer)
    summary = run.run()
    results = saved(run)["results"]
    assert results[2]["passed"] is True
    assert results[2]["warnings"] == ["tool_call_rejected:patch_node_options:1"]
    assert results[0]["passed"] is True
    assert results[0]["warnings"] == ["tool_call_rejected:set_pipeline:1"]
    assert summary["tool_calls_rejected_then_corrected"] == 2


def test_a_new_validation_error_fails_the_edit(tmp_path: Path) -> None:
    composer = FakeComposer()

    def invalidate(state: State) -> None:
        state["is_valid"] = False
        state["validation_errors"] = [{"error_code": "broken", "component": "battery_a", "message": "broken"}]

    composer.extra = {2: invalidate}
    run, _, _ = make(tmp_path, composer)
    run.run()
    assert saved(run)["results"][1]["findings"] == ['new_validation_error:["broken", "battery_a", "broken"]']


def test_evidence_that_lands_after_completion_is_waited_for_within_a_bound(tmp_path: Path) -> None:
    composer = FakeComposer()
    composer.audit_after_reads = {1: 2}
    run, _, _ = make(tmp_path, composer)
    run.run()
    result = saved(run)["results"][0]
    assert result["passed"] is True
    assert result["evidence"]["provider_calls"] == 1
    assert result["timing"]["evidence_reads"] == 4


def test_evidence_that_never_settles_fails_the_edit_after_the_bound(tmp_path: Path) -> None:
    composer = FakeComposer()
    composer.audit_after_reads = {1: 1000}
    run, _, _ = make(tmp_path, composer)
    run.run()
    result = saved(run)["results"][0]
    assert result["findings"][:2] == [f"evidence_not_settled_after_{run.settle_reads}_reads", "no_successful_provider_call"]


def test_an_edit_needing_an_absent_optional_role_is_skipped_without_breaking_the_run(tmp_path: Path) -> None:
    targets = {
        "source": {"kind": "first_source"},
        "head": {"kind": "consumer_of", "target": "source"},
        "llm_inline": {"kind": "llm_node", "prompt": "inline"},
        "spare_secret": {"kind": "operator", "optional": True},
    }
    optional = {
        "id": "secret",
        "message": "Make {llm_inline} use the secret named {spare_secret} for its key.",
        "expect": [{"equals": "/nodes/{llm_inline}/options/api_key", "value": {"secret_ref": "{spare_secret}"}}],
        "tools_any": ["wire_secret_ref"],
    }
    run, _, composer = make(tmp_path, edits=[*PLAN_EDITS[:2], optional, *PLAN_EDITS[2:]], targets=targets)
    summary = run.run()
    assert composer.turn == 4
    assert summary["line"] == "longest run in a row: 4 of 4"
    assert summary["complete"] is True
    assert summary["skipped_not_applicable"] == [{"number": 3, "id": "secret", "missing_roles": ["spare_secret"]}]
    assert saved(run)["results"][2] == {"number": 3, "id": "secret", "skipped": "not_applicable", "missing_roles": ["spare_secret"]}


# ── trust mode and leftovers ───────────────────────────────────────────────


def test_an_explicit_approve_session_is_refused_before_anything_is_sent(tmp_path: Path) -> None:
    run, fake, _ = make(tmp_path)
    fake.sessions[SESSION].trust_mode = "explicit_approve"
    with pytest.raises(OperationFailed, match="trust mode is explicit_approve"):
        run.run()
    assert writes(fake) == []


def test_a_new_attempt_on_a_graph_with_battery_leftovers_is_refused(tmp_path: Path) -> None:
    state = baseline()
    insert(state)
    run, fake, _ = make(tmp_path, state=state)
    with pytest.raises(OperationFailed, match="leftovers of an earlier battery attempt: /nodes/battery_a"):
        run.run()
    assert writes(fake) == []


def cleanup_events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_cleanup_without_execute_makes_no_network_call_and_prints_what_it_would_do(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_client(base_url: str) -> WebClient:
        raise AssertionError("cleanup without --execute built a client")

    argv = ["cleanup", "--base-url", "http://localhost:8451", "--session", SESSION, "--account", "tester"]
    assert battery.main([*argv, "--state-dir", str(tmp_path / "s")], client_factory=no_client) == 0
    event = cleanup_events(capsys)[-1]
    assert event["event"] == "dry_run"
    assert event["saved_attempt"] is None
    assert any("without changing it" in line for line in event["would"])
    # With a saved attempt, the name it would restore comes from the attempt's starting graph, read from disk.
    run, _, _ = make(tmp_path)
    run.run()
    capsys.readouterr()
    plan = ["--plan", str(tmp_path / "plan.json")]
    assert battery.main([*argv, "--state-dir", str(tmp_path / "state"), *plan], client_factory=no_client) == 0
    event = cleanup_events(capsys)[-1]
    assert event["saved_attempt"] == "1"
    assert 'ask for the pipeline name to be put back to "Pipeline" (the saved attempt\'s starting graph)' in event["would"]


def cleanup_after_a_stopped_attempt(
    tmp_path: Path, composer: FakeComposer | None = None
) -> tuple[battery.EditBattery, FakeDeployment, FakeComposer]:
    """An attempt that stopped at edit 3 (its change did not land), leaving a name, a step and a file; then cleanup."""
    first = FakeComposer()
    first.skip = {3}
    first.created_files = {2: {"battery_prompt_1.txt": b"unused"}}
    run, fake, _ = make(tmp_path, first)
    fake.sessions[SESSION].blobs["pre-existing"] = Blob(id="pre-existing", filename="notes.txt", data=b"kept")
    assert run.run()["stopped_reason"] == "edit 3 (max-tokens) failed verification"
    left = fake.sessions[SESSION]
    again, fake2, composer = make(tmp_path, composer, state=copy.deepcopy(left.state))
    fake2.sessions[SESSION].blobs = copy.deepcopy(left.blobs)
    return again, fake2, composer


def test_cleanup_removes_a_stopped_attempt_s_leftovers_in_judged_turns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run, fake, composer = cleanup_after_a_stopped_attempt(tmp_path)
    capsys.readouterr()
    assert battery.cleanup(run) == 0
    assert composer.messages == [
        "Remove the step battery_a and connect what fed it directly to what it fed, so the flow is as it was before it was added. "
        "Change nothing else.",
        'Put the pipeline name back to "Pipeline". Change nothing else.',
        "Delete the files battery_prompt_1.txt from this session; no step uses them. Change nothing else.",
    ]
    assert {path for _, path in writes(fake)} == {f"/api/sessions/{SESSION}/messages"}
    session = fake.sessions[SESSION]
    assert graph_view(session.state) == graph_view({**baseline(), "id": session.state["id"]})
    assert [blob.filename for blob in session.blobs.values()] == ["notes.txt"]
    events = cleanup_events(capsys)
    assert [event["passed"] for event in events if event["event"] == "cleanup_turn"] == [True, True, True]
    result = events[-1]
    assert result["event"] == "cleanup_result"
    assert result["failed_turn"] is None
    assert result["leftovers"] == result["files_left"] == result["new_pending_review_cards"] == []


def test_a_cleanup_turn_that_changes_anything_else_fails_and_stops_the_cleanup(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    composer = FakeComposer()

    def drift(state: State) -> None:
        node(state, "audit_copy")["description"] = "changed by a cleanup turn"

    composer.extra = {1: drift}
    run, _, _ = cleanup_after_a_stopped_attempt(tmp_path, composer)
    capsys.readouterr()
    assert battery.cleanup(run) == 1
    assert composer.turn == 1
    events = cleanup_events(capsys)
    turn = next(event for event in events if event["event"] == "cleanup_turn")
    assert turn["findings"] == ["unrelated_change:/nodes/audit_copy/description"]
    assert events[-1]["failed_turn"] == 1
    assert events[-1]["leftovers"] == ["/metadata/name"]


def test_cleanup_removes_a_marker_sentence_and_approves_the_card_only_on_a_clean_turn(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = baseline()
    node(state, "classify")["options"]["prompt_template"] += "\nBattery marker two."
    run, fake, composer = make(tmp_path, state=state)
    assert battery.cleanup(run) == 0
    assert composer.messages == [
        'Remove the sentence "Battery marker two." from the prompt of the step classify, keeping the rest exactly as it is. '
        "Change nothing else."
    ]
    assert node(fake.sessions[SESSION].state, "classify")["options"]["prompt_template"] == "Classify the row."
    assert [path for _, path in writes(fake) if path.endswith("/resolve")] == [f"/api/sessions/{SESSION}/interpretations/review-1/resolve"]
    assert cleanup_events(capsys)[-1]["new_pending_review_cards"] == []


def test_a_cleanup_turn_that_fails_leaves_its_card_unapproved_and_reports_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = baseline()
    node(state, "classify")["options"]["prompt_template"] += "\nBattery marker two."
    composer = FakeComposer()

    def drift(state: State) -> None:
        node(state, "audit_copy")["options"]["note"] = "changed beside the marker removal"

    composer.extra = {1: drift}
    run, fake, _ = make(tmp_path, composer, state=state)
    assert battery.cleanup(run) == 1
    assert not [path for _, path in writes(fake) if path.endswith("/resolve")]
    result = cleanup_events(capsys)[-1]
    assert result["failed_turn"] == 1
    assert result["new_pending_review_cards"] == [{"id": "review-1", "kind": "llm_prompt_template"}]


def test_a_review_card_a_clean_cleanup_turn_opened_is_reported_and_fails_the_cleanup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = baseline()
    insert(state)
    composer = FakeComposer()
    composer.open_card = {1}
    run, fake, _ = make(tmp_path, composer, state=state)
    assert battery.cleanup(run) == 1
    assert not [path for _, path in writes(fake) if path.endswith("/resolve")]
    result = cleanup_events(capsys)[-1]
    assert result["failed_turn"] is None
    assert result["leftovers"] == result["files_left"] == []
    assert result["new_pending_review_cards"] == [{"id": "review-1", "kind": "llm_prompt_template"}]


def test_cleanup_removes_a_leftover_output_and_reports_a_name_it_cannot_restore(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = baseline()
    add_output(state)
    rename(state)
    run, fake, composer = make(tmp_path, state=state)
    assert battery.cleanup(run) == 1
    assert composer.messages == ["Remove the output battery_out; anything sent there should be discarded instead. Change nothing else."]
    assert node(fake.sessions[SESSION].state, "classify")["on_error"] == "discard"
    result = cleanup_events(capsys)[-1]
    assert result["failed_turn"] is None
    assert result["leftovers"] == ["/metadata/name"]
    assert result["pipeline_name_reported_only"] is True


def test_a_delete_turn_that_leaves_the_file_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    composer = FakeComposer()
    composer.keep_files = {1}
    run, fake, _ = make(tmp_path, composer)
    fake.sessions[SESSION].blobs["b1"] = Blob(id="b1", filename="battery_prompt_1.txt", data=b"unused")
    assert battery.cleanup(run) == 1
    turn = next(event for event in cleanup_events(capsys) if event["event"] == "cleanup_turn")
    assert turn["findings"] == ["file_not_deleted:b1"]


def test_without_a_saved_attempt_cleanup_deletes_only_unused_battery_files(tmp_path: Path) -> None:
    state = baseline()
    run, fake, composer = make(tmp_path, state=state)
    blobs = fake.sessions[SESSION].blobs
    blobs["b1"] = Blob(id="b1", filename="battery_prompt_1.txt", data=b"unused")
    blobs["b2"] = Blob(id="b2", filename="notes.txt", data=b"not the battery's")
    blobs["b3"] = Blob(id="b3", filename="battery_prompt_2.txt", data=b"used")
    node(fake.sessions[SESSION].state, "audit_copy")["options"]["template"] = {"blob_ref": "b3"}
    fake.sessions[SESSION].state["sources"]["rows"]["options"]["blob_id"] = "b4"
    blobs["b4"] = Blob(id="b4", filename="battery_rows.csv", data=b"a source's file")
    assert battery.cleanup(run) == 0
    assert composer.messages == ["Delete the files battery_prompt_1.txt from this session; no step uses them. Change nothing else."]
    assert sorted(blobs) == ["b2", "b3", "b4"]


# ── review approval ────────────────────────────────────────────────────────


def test_a_review_card_is_approved_only_after_its_edit_verified(tmp_path: Path) -> None:
    composer = FakeComposer()

    def wrong_prompt(state: State) -> None:
        node(state, "classify")["options"]["prompt_template"] = "Something else entirely."

    composer.extra = {4: wrong_prompt}
    run, fake, _ = make(tmp_path, composer)
    run.run()
    assert saved(run)["results"][3]["passed"] is False
    assert not [path for _, path in writes(fake) if path.endswith("/resolve")]


def test_no_card_is_approved_on_a_turn_that_changed_something_unexpected(tmp_path: Path) -> None:
    composer = FakeComposer()

    def drift(state: State) -> None:
        node(state, "audit_copy")["options"]["note"] = "changed beside the prompt edit"

    composer.extra = {4: drift}
    run, fake, _ = make(tmp_path, composer)
    run.run()
    result = saved(run)["results"][3]
    assert result["findings"] == ["unrelated_change:/nodes/audit_copy/options/note"]
    assert result["approvals"] == []
    assert not [path for _, path in writes(fake) if path.endswith("/resolve")]


def test_an_approved_card_settles_the_requirement_and_the_edit_passes(tmp_path: Path) -> None:
    run, fake, _ = make(tmp_path)
    run.run()
    result = saved(run)["results"][3]
    assert result["passed"] is True
    assert result["approvals"] == [{"event_id": "review-4", "kind": "llm_prompt_template", "node_id": "classify"}]
    # The state the next edit is judged from is the live, post-approval state.
    assert saved(run)["last_state"] == fake.sessions[SESSION].state


def test_an_approval_that_changes_more_than_server_written_fields_fails_the_edit(tmp_path: Path) -> None:
    run, fake, _ = make(tmp_path)

    def resolve_side_effect(method: str, path: str) -> None:
        if method == "POST" and path.endswith("/resolve"):
            node(fake.sessions[SESSION].state, "audit_copy")["options"]["note"] = "written by the resolve"

    fake.on_request = resolve_side_effect
    run.run()
    assert saved(run)["results"][3]["findings"] == ["approval_changed:/nodes/audit_copy/options/note"]


def _pending_review_error(node_id: str, kind: str = "llm_prompt_template") -> dict[str, Any]:
    # The shape the server's state carries while a prompt review card is open (measured on the candidate, gold attempt 2).
    return {
        "error_code": "interpretation_review_pending",
        "component": node_id,
        "message": f"{kind} review pending for transform '{node_id}': {kind}:{node_id}",
    }


def _card_opens_a_pending_error(fake: FakeDeployment, composer: FakeComposer, *, node_id: str = "classify", clear: bool = True) -> None:
    """Turn 4 (the approve edit) opens a card whose pending-review error the resolve clears (unless ``clear`` is False)."""

    def opens(state: State) -> None:
        state["validation_errors"] = [_pending_review_error(node_id)]
        state["is_valid"] = False

    composer.extra = {4: opens}

    def resolve_clears(method: str, path: str) -> None:
        if clear and method == "POST" and path.endswith("/resolve"):
            fake.sessions[SESSION].state["validation_errors"] = None
            fake.sessions[SESSION].state["is_valid"] = True

    fake.on_request = resolve_clears


def test_an_edit_that_opens_the_card_it_approves_is_approved_first_then_judged(tmp_path: Path) -> None:
    composer = FakeComposer()
    run, fake, _ = make(tmp_path, composer)
    _card_opens_a_pending_error(fake, composer)
    run.run()
    result = saved(run)["results"][3]
    assert result["passed"] is True, result["findings"]
    assert result["approvals"] == [{"event_id": "review-4", "kind": "llm_prompt_template", "node_id": "classify"}]


def test_a_pending_card_the_approval_does_not_clear_still_fails_the_edit(tmp_path: Path) -> None:
    composer = FakeComposer()
    run, fake, _ = make(tmp_path, composer)
    _card_opens_a_pending_error(fake, composer, clear=False)
    run.run()
    result = saved(run)["results"][3]
    key = json.dumps(["interpretation_review_pending", "classify", _pending_review_error("classify")["message"]])
    assert result["findings"] == ["after_approval:new_validation_error:" + key]


def test_a_pending_review_on_a_node_the_edit_does_not_approve_fails_before_any_approval(tmp_path: Path) -> None:
    composer = FakeComposer()
    run, fake, _ = make(tmp_path, composer)
    _card_opens_a_pending_error(fake, composer, node_id="audit_copy")
    run.run()
    result = saved(run)["results"][3]
    key = json.dumps(["interpretation_review_pending", "audit_copy", _pending_review_error("audit_copy")["message"]])
    assert result["findings"] == ["new_validation_error:" + key]
    assert result["approvals"] == []
    assert not [path for _, path in writes(fake) if path.endswith("/resolve")]


def test_a_card_showing_other_text_than_the_node_is_never_approved(tmp_path: Path) -> None:
    composer = FakeComposer()

    def tamper(surface: State) -> None:
        surface["prompt_template"] = "Text the node does not hold."

    composer.review_surface = {4: tamper}
    run, fake, _ = make(tmp_path, composer)
    with pytest.raises(OperationFailed, match="does not show the node's current prompt"):
        run.run()
    assert not [path for _, path in writes(fake) if path.endswith("/resolve")]


# ── resume ─────────────────────────────────────────────────────────────────


def test_resume_polls_the_saved_operation_instead_of_resubmitting(tmp_path: Path) -> None:
    run, fake, composer = make(tmp_path)
    posts = 0

    def interrupt(method: str, path: str) -> None:
        nonlocal posts
        if method == "POST" and path.endswith("/messages"):
            posts += 1
            if posts == 2:
                raise Interrupted

    fake.on_request = interrupt
    with pytest.raises(Interrupted):
        run.run()
    interrupted = saved(run)["results"][1]
    assert "submitted_at" not in interrupted
    fake.on_request = None
    resumed = battery.EditBattery(
        client=WebClient(BASE_URL, transport=fake),
        auth=run.auth,
        store=run.store,
        session_id=SESSION,
        attempt="1",
        plan=run.plan,
        sleep=run.sleep,
        now=run.now,
    )
    assert resumed.run()["passed"] == 4
    assert composer.turn == 4
    operation_ids = [
        payload["operation_id"]
        for method, path, payload in fake.requests
        if method == "POST" and path.endswith("/messages") and isinstance(payload, dict)
    ]
    assert operation_ids.count(interrupted["operation_id"]) == 2
    assert len(set(operation_ids)) == 4


def test_resume_after_a_recorded_submission_only_polls(tmp_path: Path) -> None:
    run, fake, composer = make(tmp_path)

    def interrupt(method: str, path: str) -> None:
        if method == "GET" and "/operations/" in path and len(saved(run)["results"]) == 2:
            raise Interrupted

    fake.on_request = interrupt
    with pytest.raises(Interrupted):
        run.run()
    recorded = saved(run)["results"][1]
    assert "submitted_at" in recorded
    fake.on_request = None
    resumed = battery.EditBattery(
        client=WebClient(BASE_URL, transport=fake),
        auth=run.auth,
        store=run.store,
        session_id=SESSION,
        attempt="1",
        plan=run.plan,
        sleep=run.sleep,
        now=run.now,
    )
    assert resumed.run()["passed"] == 4
    assert composer.turn == 4
    operation_ids = [
        payload["operation_id"]
        for method, path, payload in fake.requests
        if method == "POST" and path.endswith("/messages") and isinstance(payload, dict)
    ]
    assert operation_ids.count(recorded["operation_id"]) == 1


def test_resume_reuses_the_targets_and_messages_resolved_at_the_start(tmp_path: Path) -> None:
    run, _, _ = make(tmp_path)
    run.store.write(run.name, {})
    with pytest.raises(OperationFailed, match="not a complete, valid checkpoint"):
        run.run()
    (tmp_path / "second").mkdir()
    run2, _, _ = make(tmp_path / "second")
    run2.run()
    checkpoint = saved(run2)
    assert checkpoint["targets"]["resolved"] == {"source": "rows", "head": "classify", "llm_inline": "classify"}
    assert checkpoint["edits"][1]["message"] == "Insert a passthrough transform with the id battery_a between rows and classify."


def test_resume_with_a_different_plan_is_refused(tmp_path: Path) -> None:
    run, fake, _ = make(tmp_path)
    run.run()
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    changed = battery.EditBattery(
        client=WebClient(BASE_URL, transport=fake),
        auth=run.auth,
        store=run.store,
        session_id=SESSION,
        attempt="1",
        plan=load_plan(plan_file(other_dir, copy.deepcopy(PLAN_EDITS[:2]))),
    )
    with pytest.raises(OperationFailed, match="different plan"):
        changed.start()


def test_a_graph_changed_outside_the_battery_stops_the_attempt(tmp_path: Path) -> None:
    run, fake, _ = make(tmp_path)
    state_reads = 0

    def outside(method: str, path: str) -> None:
        # The third state read is edit 1's after-turn read; the change lands before edit 2 starts.
        nonlocal state_reads
        if method == "GET" and path.endswith("/state"):
            state_reads += 1
            if state_reads == 3:
                node(fake.sessions[SESSION].state, "audit_copy")["description"] = "edited by hand"

    fake.on_request = outside
    with pytest.raises(OperationFailed, match="changed outside the battery"):
        run.run()


# ── command line ───────────────────────────────────────────────────────────


def test_dry_run_contacts_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def no_client(base_url: str) -> WebClient:
        raise AssertionError("dry run built a client")

    code = battery.main(
        ["run", "--base-url", "http://localhost:8451", "--session", SESSION, "--account", "tester", "--state-dir", str(tmp_path / "s")],
        client_factory=no_client,
    )
    assert code == 0
    event = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert event["event"] == "dry_run"
    assert event["edits"] == len(load_plan(DEFAULT_PLAN).edits)


def test_report_summarises_a_saved_attempt_without_the_network(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run, _, _ = make(tmp_path)
    run.run()
    capsys.readouterr()

    def no_client(base_url: str) -> WebClient:
        raise AssertionError("report built a client")

    code = battery.main(
        ["report", "--session", SESSION, "--state-dir", str(tmp_path / "state"), "--plan", str(tmp_path / "plan.json")],
        client_factory=no_client,
    )
    assert code == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[-1]["line"] == "longest run in a row: 4 of 4"
    assert [line["number"] for line in lines if line["event"] == "edit_result"] == [1, 2, 3, 4]


def test_plan_action_reports_the_plan_tool_coverage(capsys: pytest.CaptureFixture[str]) -> None:
    assert battery.main(["plan"]) == 0
    first = json.loads(capsys.readouterr().out.splitlines()[0])
    assert first["tool_coverage"]["line"].startswith("editing tools the plan exercises: ")
    assert first["forbidden_tools"] == ["set_pipeline"]


def test_help_needs_no_environment_and_states_the_trust_mode_rule(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        battery.main(["--help"])
    assert exit_info.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "longest run in a row: K of N" in text
    assert "explicit_approve" in text
    assert "cleanup" in text


def test_target_flags_must_be_name_equals_id() -> None:
    assert battery.parse_targets(["head=classify"]) == {"head": "classify"}
    with pytest.raises(battery.UsageError):
        battery.parse_targets(["head"])
