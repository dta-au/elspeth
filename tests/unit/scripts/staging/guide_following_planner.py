"""The Composer tool calls that make each change of the 50-edit plan, by edit id, as the Composer's own guide teaches them.

A stand-in for the language model only: :mod:`tests.unit.scripts.staging.test_gold_plan_real_server`
sends these calls through the real provider seam, compose loop, tools and
validation. Where two tools give the right result it takes the one the guide
names first. An edit the plan gains needs an entry here.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from elspeth.web.interpretation_state import PROMPT_SHIELD_USER_TERM, PROMPT_SHIELD_WARNING_DRAFT

type JsonObject = dict[str, Any]
type ToolCall = tuple[str, JsonObject]
# One planner answer: its tool calls, or how to make them from the conversation so far.
type Answer = Sequence[ToolCall] | Callable[[Sequence[Mapping[str, Any]]], Sequence[ToolCall]]

PROFILE = "task-role"
FIRST_SECRET = "BATTERY_ADDRESS_ONE"
SECOND_SECRET = "BATTERY_ADDRESS_TWO"
OBSERVED: JsonObject = {"mode": "observed"}
ORDER_COLUMNS: JsonObject = {"mode": "fixed", "fields": ["order_id: str", "region_code: str", "item: str", "quantity: int"]}
SHIELD_DECISION = {"kind": "pipeline_decision", "user_term": PROMPT_SHIELD_USER_TERM}
# Options the server owns: a step that is re-sent whole leaves them out.
SERVER_OPTIONS = ("approved_prompt_artifact_hash", "interpretation_requirements")


def last_tool_data(messages: Sequence[Mapping[str, Any]]) -> JsonObject:
    """The ``data`` of the newest tool result in the conversation."""
    result = next(message for message in reversed(messages) if message["role"] == "tool")
    data: JsonObject = json.loads(result["content"])["data"]
    return data


@dataclass(frozen=True, slots=True)
class Planner:
    """What the planner sees when a message arrives: the graph, the session's files by name, and the plan's targets."""

    session_id: str
    state: JsonObject
    baseline: JsonObject
    files: Mapping[str, str]
    targets: Mapping[str, str]
    read_file: Callable[[str], str]

    # -- the graph ---------------------------------------------------------

    def step(self, step_id: str) -> JsonObject:
        return next(node for node in self.state["nodes"] if node["id"] == step_id)

    def output(self, name: str) -> JsonObject:
        return next(output for output in self.state["outputs"] if output["name"] == name)

    def description_was(self, collection: str, key: str, name: str) -> str:
        found = next(item for item in self.baseline[collection] if item[key] == name)
        return found["description"] or "" if "description" in found else ""

    # -- calls -------------------------------------------------------------

    def resend(self, step_id: str, **changes: Any) -> ToolCall:
        """The whole step again with ``changes``, as a description or a gate condition needs."""
        step = {key: value for key, value in {**self.step(step_id), **changes}.items() if value is not None}
        step["options"] = {key: value for key, value in step["options"].items() if key not in SERVER_OPTIONS}
        if not step["options"]:
            del step["options"]
        return "upsert_node", step

    def reroute(self, step_id: str, **changes: str) -> ToolCall:
        step = self.step(step_id)
        routing = {key: step[key] for key in ("id", "node_type", "input", "on_success", "on_error") if step[key] is not None}
        return "upsert_node", {**routing, **changes, "routing_only": True}

    def insert_before(self, new_id: str, successor: str) -> list[ToolCall]:
        """A passthrough in front of a step whose failures are routed, where a splice is refused."""
        step = {"id": new_id, "node_type": "transform", "plugin": "passthrough", "input": self.step(successor)["input"]}
        step |= {"on_success": f"{new_id}_rows", "on_error": "discard", "options": {"schema": OBSERVED}}
        return [("upsert_node", step), self.reroute(successor, input=f"{new_id}_rows")]

    def splice(self, before: str, after: str, new_id: str, plugin: str, options: JsonObject) -> ToolCall:
        node = {"id": new_id, "plugin": plugin, "options": {"schema": OBSERVED, **options}, "on_error": "discard"}
        return "splice_transform", {"predecessor_id": before, "successor_id": after, "node": node}

    def path(self, file_name: str) -> str:
        return f"outputs/{self.session_id}/{file_name}"

    def json_output(self, name: str) -> ToolCall:
        options = {"path": self.path(f"{name}.jsonl"), "format": "jsonl", "mode": "write", "schema": OBSERVED}
        options["collision_policy"] = "auto_increment"
        return "set_output", {"sink_name": name, "plugin": "json", "options": options, "on_write_failure": "discard"}

    def describe_output(self, name: str, text: str) -> ToolCall:
        kept = {key: self.output(name)[key] for key in ("plugin", "options", "on_write_failure")}
        return "set_output", {"sink_name": name, **kept, "description": text}

    def read_orders(self, source: str, file_name: str, route: str) -> ToolCall:
        call: JsonObject = {"source_name": source, "blob_id": self.files[file_name], "on_success": route}
        return "set_source_from_blob", {**call, "on_validation_failure": "discard", "options": {"schema": ORDER_COLUMNS}}

    def read_notes(self, *file_names: str) -> ToolCall:
        call: JsonObject = {"source_name": "battery_notes", "blob_ids": [self.files[name] for name in file_names]}
        return "set_source_from_blobs", {**call, "on_success": "battery_out", "on_validation_failure": "discard"}

    def patch_step(self, step_id: str, **options: Any) -> ToolCall:
        return "patch_node_options", {"node_id": step_id, "patch": options}

    def label(self, edge_id: str, start: str, end: str, edge_type: str, text: str) -> ToolCall:
        return "upsert_edge", {"id": edge_id, "from_node": start, "to_node": end, "edge_type": edge_type, "label": text}

    def new_prompt_file(self, file_name: str, change: Callable[[str], str]) -> list[Answer]:
        """The changed prompt in a new file, then the step pointed at that file."""
        step = self.targets["llm_file"]
        text = change(self.read_file(self.step(step)["options"]["prompt_template"]["blob_ref"]))

        def use_the_file(messages: Sequence[Mapping[str, Any]]) -> Sequence[ToolCall]:
            place = f"node:{step}.options.prompt_template"
            return [("wire_blob_inline_ref", {"field_path": place, "blob_id": last_tool_data(messages)["blob_id"]})]

        return [[("create_blob", {"filename": file_name, "mime_type": "text/plain", "content": text})], use_the_file]

    def reword_note(self, old: str, new: str) -> list[Answer]:
        def change(messages: Sequence[Mapping[str, Any]]) -> Sequence[ToolCall]:
            data = last_tool_data(messages)
            prompt = next(target for target in data["targets"] if target["target"]["option"] == "prompt_template")
            call = {"target": prompt["target"], "expected_sha256": prompt["sha256"], "expected_state_id": data["state_id"]}
            return [("change_substring", {**call, "edits": [{"old": old, "replacement": new, "replace_all": False}]})]

        return [[("inspect_prompt_targets", {"node_id": "battery_note"})], change]

    # -- the plan ----------------------------------------------------------

    def answers(self, edit_id: str) -> list[Answer]:
        """The planner's answers, in order, to the edit's message (before its closing reply)."""
        head, llm, output = (self.targets[role] for role in ("head", "llm_file", "output"))
        main = self.targets["source"]
        sources, metadata = self.state["sources"], self.baseline["metadata"]

        def named(**fields: str) -> list[Answer]:
            return [[("set_metadata", {"patch": fields})]]

        def remove(*step_ids: str) -> list[ToolCall]:
            return [("remove_node", {"id": step_id}) for step_id in step_ids]

        def clear(*names: str) -> list[ToolCall]:
            return [("clear_source", {"source_name": name}) for name in names]

        def database() -> list[ToolCall]:
            options = {"table": "battery_stock", "schema": ORDER_COLUMNS, "if_exists": "append", "url": {"secret_ref": FIRST_SECRET}}
            options["effect_ledger"] = {"table": "_elspeth_battery_effects", "permissions": ["select", "insert"]}
            sink = {"sink_name": "battery_db", "plugin": "database", "options": options, "on_write_failure": "discard"}
            return [self.read_orders("battery_stock", "orders_c.csv", "battery_db"), ("set_output", sink)]

        def trim() -> list[ToolCall]:
            step: JsonObject = {"id": "battery_trim", "node_type": "transform", "plugin": "truncate", "input": "battery_rows"}
            step |= {"on_success": "battery_out", "on_error": "discard"}
            step["options"] = {"schema": OBSERVED, "fields": {"item": 20}, "suffix": "..."}
            rebind = {"source_name": "battery_orders", "blob_id": self.files["orders_b.csv"], "on_success": "battery_rows"}
            return [("upsert_node", step), ("set_source_from_blob", rebind)]

        def totals() -> list[ToolCall]:
            step: JsonObject = {"id": "battery_totals", "node_type": "aggregation", "plugin": "batch_stats", "input": "battery_short"}
            step |= {"on_success": "battery_out", "on_error": "discard", "trigger": {"count": 2}, "output_mode": "transform"}
            step["options"] = {"schema": OBSERVED, "value_field": "quantity"}
            return [("upsert_node", step), self.reroute("battery_trim", on_success="battery_short")]

        def join() -> list[ToolCall]:
            queue = {"id": "battery_all", "node_type": "queue", "input": "battery_all"}
            both = [("battery_more", "orders_a.csv"), ("battery_orders", "orders_b.csv")]
            reads = [self.read_orders(source, name, "battery_all") for source, name in both]
            return [*reads, ("upsert_node", queue), self.reroute("battery_trim", input="battery_all")]

        def gate() -> list[ToolCall]:
            step: JsonObject = {"id": "battery_gate", "node_type": "gate", "input": "battery_short", "condition": "row['quantity'] > 2"}
            step["on_error"] = "discard"
            step["routes"] = {"true": "battery_out", "false": "battery_rejects"}
            return [self.json_output("battery_rejects"), ("upsert_node", step), self.reroute("battery_trim", on_success="battery_short")]

        def ideas() -> ToolCall:
            options = {"profile": PROFILE, "schema": OBSERVED, "prompt_template": "Name one test product.", "response_field": "idea"}
            call = {"source_name": "battery_ideas", "plugin": "llm", "on_success": "battery_out", "options": options}
            return "set_source", {**call, "on_validation_failure": "discard"}

        note = {
            "profile": PROFILE,
            "system_prompt": "You describe products.",
            "prompt_template": "Describe {{ row['item'] }} in one short sentence.",
            "required_input_fields": ["item"],
            "response_field": "battery_note",
        }
        tone = {"filename": "battery_tone.txt", "mime_type": "text/plain", "content": "Write plainly."}
        table: dict[str, Callable[[], list[Answer]]] = {
            "rename-pipeline": lambda: named(name="Battery check"),
            "pipeline-description": lambda: named(description="Edited by the Composer edit battery."),
            "insert-a": lambda: [self.insert_before("battery_a", head)],
            "describe-a": lambda: [[self.resend("battery_a", description="Battery step A.")]],
            "insert-b": lambda: [self.insert_before("battery_b", head)],
            "insert-c": lambda: [[self.splice(main, "battery_a", "battery_c", "passthrough", {})]],
            "describe-head": lambda: [[self.resend(head, description="Battery-edited description.")]],
            "move-c": lambda: [
                [
                    self.reroute("battery_a", input=sources[main]["on_success"], on_success="after_a"),
                    self.reroute("battery_c", input="after_a", on_success="after_c"),
                    self.reroute("battery_b", input="after_c"),
                ]
            ],
            "rename-b": lambda: [[*remove("battery_b"), self.resend("battery_b", id="battery_d")]],
            "add-output": lambda: [[self.json_output("battery_out"), self.reroute("battery_d", on_error="battery_out")]],
            "output-path": lambda: [
                [("patch_output_options", {"sink_name": "battery_out", "patch": {"path": self.path("battery_errors.jsonl")}})]
            ],
            "route-c-errors": lambda: [[self.reroute("battery_c", on_error="battery_out")]],
            "describe-output": lambda: [[self.describe_output("battery_out", "Rows that failed in battery steps.")]],
            "describe-llm": lambda: [[self.resend(llm, description="Battery-edited LLM step.")]],
            "file-new-1": lambda: self.new_prompt_file("battery_prompt_1.txt", lambda text: text.rstrip() + "\nBattery file marker one."),
            "file-change-1": lambda: self.new_prompt_file(
                "battery_prompt_1_two.txt", lambda text: text.replace("Battery file marker one.", "Battery file marker two.")
            ),
            "file-remove-1": lambda: self.new_prompt_file(
                "battery_prompt_1_three.txt", lambda text: text.replace("Battery file marker two.", "")
            ),
            "add-source": lambda: [[self.read_orders("battery_orders", "orders_a.csv", "battery_out")]],
            "swap-source-file": lambda: [
                [
                    (
                        "set_source_from_blob",
                        {"source_name": "battery_orders", "blob_id": self.files["orders_b.csv"], "on_success": "battery_out"},
                    )
                ]
            ],
            "insert-trim": lambda: [trim()],
            "trim-length": lambda: [[self.patch_step("battery_trim", fields={"item": 12})]],
            "trim-ending": lambda: [[self.patch_step("battery_trim", suffix=" (cut)")]],
            "label-flow": lambda: [[self.label("flow", "battery_orders", "battery_trim", "on_success", "Test orders")]],
            "label-errors": lambda: [[self.label("failures", "battery_trim", "battery_out", "on_error", "Could not shorten")]],
            "remove-error-connection": lambda: [[("remove_edge", {"id": "failures"}), self.reroute("battery_trim", on_error="discard")]],
            "remove-flow-label": lambda: [[("remove_edge", {"id": "flow"})]],
            "insert-note": lambda: [
                [self.splice("battery_orders", "battery_trim", "battery_note", "llm", note)],
                # No shield stands in front of the step, so the guide has the model put that to the user.
                [self.patch_step("battery_note", interpretation_requirements=[{**SHIELD_DECISION, "draft": PROMPT_SHIELD_WARNING_DRAFT}])],
                [("request_interpretation_review", {"affected_node_id": "battery_note", **SHIELD_DECISION})],
            ],
            "note-wording": lambda: self.reword_note("one short sentence", "two short sentences"),
            "note-wording-2": lambda: self.reword_note("Describe", "Explain"),
            "remove-note": lambda: [[*remove("battery_note"), self.reroute("battery_trim", input=sources["battery_orders"]["on_success"])]],
            "insert-totals": lambda: [totals()],
            "group-totals": lambda: [[self.patch_step("battery_totals", group_by="region_code")]],
            "batch-size": lambda: [[self.resend("battery_totals", trigger={"count": 3})]],
            "join-sources": lambda: [join()],
            "remove-totals": lambda: [[*remove("battery_totals"), self.reroute("battery_trim", on_success="battery_out")]],
            "insert-gate": lambda: [gate()],
            "gate-limit": lambda: [[self.resend("battery_gate", condition="row['quantity'] > 3")]],
            "remove-gate": lambda: [
                [
                    *remove("battery_gate"),
                    ("remove_output", {"sink_name": "battery_rejects"}),
                    self.reroute("battery_trim", on_success="battery_out"),
                ]
            ],
            "add-files-source": lambda: [[self.read_notes("notes_a.txt", "notes_b.txt")]],
            "add-one-file": lambda: [[self.read_notes("notes_a.txt", "notes_b.txt", "notes_c.txt")]],
            "add-llm-source": lambda: [[ideas()]],
            "llm-source-prompt": lambda: [
                [("patch_source_options", {"source_name": "battery_ideas", "patch": {"prompt_template": "Name one test city."}})]
            ],
            "remove-llm-source": lambda: [clear("battery_ideas")],
            "remove-files-source": lambda: [clear("battery_notes")],
            "write-file": lambda: [[("create_blob", tone)]],
            "change-file": lambda: [[("update_blob", {"blob_id": self.files["battery_tone.txt"], "content": "Write plainly and kindly."})]],
            "delete-file": lambda: [[("delete_blob", {"blob_id": self.files["battery_tone.txt"]})]],
            "add-database": lambda: [database()],
            "switch-secret": lambda: [
                [("wire_secret_ref", {"name": SECOND_SECRET, "target": "output", "target_id": "battery_db", "option_key": "url"})]
            ],
            "remove-database": lambda: [[*clear("battery_stock"), ("remove_output", {"sink_name": "battery_db"})]],
            "remove-branch": lambda: [[*remove("battery_trim", "battery_all"), *clear("battery_orders", "battery_more")]],
            "unroute-c-errors": lambda: [[self.reroute("battery_c", on_error="discard")]],
            "remove-output": lambda: [[self.reroute("battery_d", on_error="discard"), ("remove_output", {"sink_name": "battery_out"})]],
            "remove-c": lambda: [[*remove("battery_c"), self.reroute("battery_d", input=self.step("battery_a")["on_success"])]],
            "remove-d": lambda: [[*remove("battery_d"), self.reroute("battery_a", on_success=self.step(head)["input"])]],
            "remove-a": lambda: [[*remove("battery_a"), self.reroute(head, input=sources[main]["on_success"])]],
            "describe-output-existing": lambda: [[self.describe_output(output, "Battery-edited output.")]],
            "restore-output-description": lambda: [[self.describe_output(output, self.description_was("outputs", "name", output))]],
            "output-indent": lambda: [[("patch_output_options", {"sink_name": output, "patch": {"indent": 2}})]],
            "restore-output-indent": lambda: [[("patch_output_options", {"sink_name": output, "patch": {"indent": None}})]],
            "restore-llm-description": lambda: [[self.resend(llm, description=self.description_was("nodes", "id", llm))]],
            "restore-head-description": lambda: [[self.resend(head, description=self.description_was("nodes", "id", head))]],
            "restore-pipeline-name": lambda: named(name=metadata["name"]),
            "restore-pipeline-description": lambda: named(description=metadata["description"] or ""),
            "source-skip-rows": lambda: [[("patch_source_options", {"source_name": main, "patch": {"skip_rows": 0}})]],
            "source-skip-rows-unset": lambda: [[("patch_source_options", {"source_name": main, "patch": {"skip_rows": None}})]],
        }
        return table[edit_id]()
