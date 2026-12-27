"""Render the public list of Composer tools from their live definitions and computed verdicts."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TypedDict

from pydantic import JsonValue, TypeAdapter

from elspeth.composer_mcp.session_tools import SESSION_TOOL_DEFS, SESSION_TOOL_EFFECTS
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.pipeline_planner import planner_terminal_tool_definition
from elspeth.web.composer.recovery_controls import recovery_tool_definitions
from elspeth.web.composer.tool_dictionary.eligibility import EntryMember, EntryPath
from elspeth.web.composer.tool_dictionary.owners import Registrar, ToolId
from elspeth.web.composer.tool_dictionary.records import ClaimRef, ComputedInventoryVerdict, InventoryRecord, InventoryVerdict
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    ClaimSelector,
    EntryDocument,
    FindingBasis,
    OutOfReach,
    ReviewedClaim,
    SharedQuestion,
)
from elspeth.web.composer.tools._dispatch import _ALL_MUTATION_TOOL_NAMES, get_tool_definitions
from elspeth.web.composer.tools.declarations import ToolKind

PAGE_PATH = "docs/reference/composer-tools.md"
BEGIN = "<!-- BEGIN GENERATED: every Composer tool (check_composer_tool_dictionary.py --write-page) -->"
END = "<!-- END GENERATED: every Composer tool -->"

_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_EFFECT = {
    (Registrar.DECLARED, ToolKind.DISCOVERY): "Reads",
    (Registrar.DECLARED, ToolKind.BLOB_DISCOVERY): "Reads files",
    (Registrar.DECLARED, ToolKind.SECRET_DISCOVERY): "Reads secret names",
    (Registrar.DECLARED, ToolKind.MUTATION): "Changes the draft",
    (Registrar.DECLARED, ToolKind.BLOB_MUTATION): "Changes files or their use",
    (Registrar.DECLARED, ToolKind.SECRET_MUTATION): "Changes the draft",
    (Registrar.ASYNC, None): "Asks an advisor or the user",
    (Registrar.PLANNER_CONTROL, None): "Ends the turn",
}
_PATHS = {
    EntryPath.DIRECT: "Python call",
    EntryPath.DISCOVERY: "Python read",
    EntryPath.WEB: "Web Composer",
    EntryPath.PLANNER: "Pipeline planner",
    EntryPath.MCP: "MCP server",
    EntryPath.APPROVAL_REPLAY: "Approved proposal",
    EntryPath.CANONICAL_COMMIT: "Pipeline commit",
    EntryPath.FROZEN_RETRY: "Retry of a commit",
}


class ToolDefinition(TypedDict):
    description: str
    parameters: dict[str, JsonValue]


def live_tool_definitions() -> dict[str, ToolDefinition]:
    """Collect each registrar's own definition. No name is listed here."""
    provider = (*recovery_tool_definitions(ToolContractDialect.NONE), planner_terminal_tool_definition(dialect=ToolContractDialect.NONE))
    raw = [*get_tool_definitions(), *SESSION_TOOL_DEFS, *(definition["function"] for definition in provider)]
    result: dict[str, ToolDefinition] = {}
    for item in raw:
        row = _OBJECT.validate_python(item)
        name, description, parameters = row["name"], row["description"], row["parameters"]
        if not isinstance(name, str) or not isinstance(description, str) or not isinstance(parameters, dict) or name in result:
            raise ValueError(f"invalid or repeated tool definition: {name}")
        result[name] = {"description": description, "parameters": parameters}
    return result


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def _type(node: JsonValue, root: dict[str, JsonValue]) -> str:
    """Name a schema position in words. An unknown shape is an error, never a silent blank."""
    if not isinstance(node, dict):
        raise ValueError(f"unsupported argument schema: {node}")
    if "$ref" in node:
        ref, definitions = node["$ref"], root.get("$defs")
        if not isinstance(ref, str) or not isinstance(definitions, dict) or ref.removeprefix("#/$defs/") not in definitions:
            raise ValueError(f"unsupported schema reference: {ref}")
        return _type(definitions[ref.removeprefix("#/$defs/")], root)
    if "const" in node:
        return f"`{node['const']}`"
    if "enum" in node and isinstance(node["enum"], list):
        return " or ".join("null" if value is None else f"`{value}`" for value in node["enum"])
    kind = node.get("type")
    if kind == "array":
        return f"array of {_type(node['items'], root)}" if "items" in node else "array"
    if isinstance(kind, str):
        return kind
    if isinstance(kind, list):
        return " or ".join(str(item) for item in kind)
    for keyword in ("anyOf", "oneOf"):
        branches = node.get(keyword)
        if isinstance(branches, list):
            return " or ".join(dict.fromkeys(_type(branch, root) for branch in branches))
    if not kind and node.keys() <= {"description", "title", "default"}:
        return "any value"
    raise ValueError(f"unsupported argument schema: {sorted(node)}")


def _arguments(name: str, schema: dict[str, JsonValue]) -> list[str]:
    properties, required = schema.get("properties", {}), schema.get("required", [])
    if not isinstance(properties, dict) or not isinstance(required, list):
        raise ValueError(f"invalid argument schema: {name}")
    if not properties:
        return [f"**`{name}`** takes no arguments.", ""]
    lines = [f"**`{name}`**", "", "| Argument | Type | Required | Description |", "|---|---|---|---|"]
    for key, node in properties.items():
        text = node.get("description", "") if isinstance(node, dict) else ""
        lines.append(f"| `{key}` | {_cell(_type(node, schema))} | {'Yes' if key in required else 'No'} | {_cell(str(text))} |")
    return [*lines, ""]


def _member(member: EntryMember) -> str:
    return member.path.value if member.dialect is None else f"{member.path.value}.{member.dialect.value}"


def _effect(record: InventoryRecord) -> str:
    """The MCP session tools share one registrar and no effect, so that each of them declares its own."""
    if record.registrar is not Registrar.MCP_MANAGEMENT:
        return _EFFECT[record.registrar, record.kind]
    effect = SESSION_TOOL_EFFECTS[record.tool.value]
    changed = [text for text, changes in (("saved sessions", effect.saved_sessions), ("the draft", effect.draft)) if changes]
    return f"Changes {' and '.join(changed)}" if changed else "Reads"


def open_questions(entries: tuple[EntryDocument, ...]) -> dict[ClaimRef, FindingBasis]:
    return {
        ClaimRef(entry.namespace, claim.id): claim.basis
        for entry in entries
        for claim in entry.claims
        if isinstance(claim, ReviewedClaim) and isinstance(claim.basis, FindingBasis)
    }


def paths_out_of_reach(entries: tuple[EntryDocument, ...]) -> tuple[tuple[ToolId, OutOfReach], ...]:
    """Every path covered by the handler test of a tool without arguments."""
    return tuple(
        (entry.namespace, item)
        for entry in entries
        for claim in entry.claims
        if isinstance(claim, ReviewedClaim)
        for item in claim.out_of_reach
    )


# The path that a shared question is about. The others of its selectors look at the tool.
_ASKED_OF = {
    ClaimSelector.WEB_TURN: EntryPath.WEB,
    ClaimSelector.PLANNER_TURN: EntryPath.PLANNER,
    ClaimSelector.MCP_SESSION: EntryPath.MCP,
    ClaimSelector.ACCEPTED_PROPOSAL: EntryPath.APPROVAL_REPLAY,
}


def concerns(question: SharedQuestion, record: InventoryRecord) -> bool:
    if question.applies is ClaimSelector.EVERY_PATH:
        return True
    if question.applies is ClaimSelector.GRAPH_MUTATIONS:
        return record.tool.value in _ALL_MUTATION_TOOL_NAMES
    return any(member.path is _ASKED_OF[question.applies] for member in record.members)


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _contract(verdict: ComputedInventoryVerdict, questions: Mapping[ClaimRef, FindingBasis]) -> str:
    if verdict.verdict is InventoryVerdict.VERIFIED:
        text = f"Verified: one argument contract on {len(verdict.entry_members)} paths"
        return f"{text}, with the shared difference below" if verdict.shared_exception else text
    if verdict.verdict is InventoryVerdict.DIVERGENT:
        return "Known difference from its rule"
    asked = sum(claim in questions for claim in verdict.outstanding)
    if asked:
        return f"Not yet verified: {_count(asked, 'open question')}, below"
    if {claim.claim_id for claim in verdict.outstanding} == {"qualification.complete"}:
        return "Not yet verified: its rules are not reviewed"
    return f"Not yet verified: {len(verdict.outstanding)} rules not fully shown"


def _taken_back(basis: FindingBasis) -> str:
    return "" if basis.because is None else f" An earlier rule was taken back: {_cell(basis.because)}"


def _open_paths(shared: tuple[SharedQuestion, ...]) -> list[str]:
    if not shared:
        return []
    asked = "One question" if len(shared) == 1 else f"{len(shared)} questions"
    return [
        f"{asked} about what a path does with every call {'is' if len(shared) == 1 else 'are'} open. A verified contract holds beside",
        "them, because it speaks of the tool alone. The dictionary is complete when every tool is verified and no question is open.",
    ]


def render_block(
    records: tuple[InventoryRecord, ...],
    verdicts: tuple[ComputedInventoryVerdict, ...],
    questions: Mapping[ClaimRef, FindingBasis],
    shared: tuple[SharedQuestion, ...],
    beyond: tuple[tuple[ToolId, OutOfReach], ...],
    unsent: Mapping[ToolId, int],
) -> str:
    """Render every tool of the inventory. A tool without a definition, or the reverse, is an error."""
    definitions = live_tool_definitions()
    names = tuple(record.tool.value for record in records)
    if tuple(verdict.tool for verdict in verdicts) != tuple(record.tool for record in records):
        raise ValueError("verdicts and tools differ")
    if set(names) != definitions.keys():
        raise ValueError(f"tools and definitions differ: {sorted(set(names) ^ definitions.keys())}")
    verified = sum(verdict.verdict is InventoryVerdict.VERIFIED for verdict in verdicts)
    lines = [
        BEGIN,
        "",
        f"The Composer has {len(names)} tools. {verified} of them {'has' if verified == 1 else 'have'} a verified contract: "
        "every rule of the tool is shown by an",
        "executed test on every path that can call it. That covers its arguments, refusals, effects, teaching and own results.",
        "The shape of the result envelope that the tools share is proven once for each path, not for each tool. Where a contract",
        "says that something always or never happens, every recorded run of the tool agrees with it, and no run outside them",
        "was looked at. In a result, a field that can be missing may be left out or sent as null: both mean that there is no value.",
        "For the tools that are not verified this proof is not complete. That alone does not mean that a fault is known.",
        *_open_paths(shared),
        "",
        "| Tool | First sentence of what a model is told | Effect | Paths | Contract |",
        "|---|---|---|---|---|",
    ]
    for record, verdict in zip(records, verdicts, strict=True):
        name = record.tool.value
        summary = re.split(r"(?<=[.!?])\s", " ".join(definitions[name]["description"].split()), maxsplit=1)[0]
        paths = ", ".join(_member(member) for member in record.members)
        contract = _contract(verdict, questions)
        if about := sum(concerns(question, record) for question in shared):
            contract += f". {_count(about, 'open question')} about its paths"
        if unshown := sum(tool == record.tool for tool, _ in beyond):
            contract += f". One handler test supports the claim that the tool never fails across {_count(unshown, 'path')}"
        if record.tool in unsent:
            number = unsent[record.tool]
            contract += f". {_count(number, 'check')} {'applies' if number == 1 else 'apply'} when the model sends the call. Acceptance uses the stored arguments."
        lines.append(f"| `{name}` | {_cell(summary)} | {_effect(record)} | {paths} | {contract} |")
    asked = [(claim, questions[claim]) for verdict in verdicts for claim in verdict.outstanding if claim in questions]
    if questions.keys() != {claim for claim, _ in asked}:
        raise ValueError("an open question belongs to no tool that owes it")
    if {tool for tool, _ in beyond} - {record.tool for record in records}:
        raise ValueError("a path out of reach belongs to no tool")
    if unsent.keys() - {record.tool for record in records}:
        raise ValueError("a duty that does not apply belongs to no tool")
    if beyond:
        lines += [
            "",
            "A tool with arguments needs a recorded failed call on every path that offers it.",
            "For each tool below, one test of its argumentless handler covers every listed path.",
            "",
        ]
    lines += [f"- `{tool.value}`, `{item.path}`: {_cell(item.reason)}" for tool, item in beyond]
    if asked:
        lines += ["", "The open questions. Nobody has settled yet which rule is right:", ""]
    for claim, basis in asked:
        lines.append(f"- `{claim.namespace.value}`, `{claim.claim_id}`: {_cell(basis.question)}{_taken_back(basis)}")
    if shared:
        lines += ["", "The open questions about the paths. Each of them concerns every tool that the path can call:", ""]
    lines += [f"- `{question.id}`: {_cell(question.basis.question)}{_taken_back(question.basis)}" for question in shared]
    lines += ["", "The paths are:", ""]
    lines += [f"- `{path.value}`: {label}" for path, label in _PATHS.items()]
    lines += [
        "",
        "`none` and `openai_strict` are the two forms in which the arguments are offered to a model.",
        "",
        "The shared difference: when a model sends a call whose arguments are not a readable JSON object, the Web Composer",
        "answers that call, while the pipeline planner drops the reply and asks again, up to twice. Nothing runs in either case.",
        "",
        "### Arguments of Every Tool",
        "",
    ]
    for name in names:
        lines += _arguments(name, definitions[name]["parameters"])
    return "\n".join([*lines, END])


def with_block(page: str, block: str) -> str:
    """Put the block between its two markers and leave every other byte of the page alone."""
    if page.count(BEGIN) != 1 or page.count(END) != 1 or page.index(BEGIN) > page.index(END):
        raise ValueError(f"{PAGE_PATH} must hold the generated tool list between its two markers")
    head, rest = page.split(BEGIN)
    return f"{head}{block}{rest.split(END)[1]}"
