"""The public tool list follows the live tools and the computed verdicts."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest
from scripts.cicd import composer_tool_page as page

from elspeth.composer_mcp.session_tools import SESSION_TOOL_NAMES
from elspeth.web.composer.tool_dictionary.checker import inventory_records
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import (
    ClaimRef,
    ComputedInventoryVerdict,
    InventoryRecord,
    InventoryVerdict,
    RequirementKind,
    evaluate_inventory,
)
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    ClaimOwner,
    ClaimSelector,
    FindingBasis,
    OutOfReach,
    SharedQuestion,
    parse_shared,
)
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.test_step1a import ENTRIES, ROOT, _assessments, _entries

type _Inventory = tuple[tuple[InventoryRecord, ...], tuple[ComputedInventoryVerdict, ...]]


@pytest.fixture(scope="module")
def inventory() -> _Inventory:
    records = inventory_records(snapshot_live_registrars(), _entries())
    proofs = {assessment.tool: assessment for assessment in _assessments()}
    return records, tuple(evaluate_inventory(record, proofs.get(record.tool)) for record in records)


def _row(block: str, name: str) -> str:
    (row,) = [line for line in block.splitlines() if line.startswith(f"| `{name}` |") and line.count(" | ") == 4]
    return row


def test_public_page_lists_every_live_tool_and_all_its_arguments(inventory: _Inventory) -> None:
    text = (ROOT / page.PAGE_PATH).read_text(encoding="utf-8")
    block = text[text.index(page.BEGIN) : text.index(page.END) + len(page.END)]
    assert (
        page.render_block(
            *inventory,
            page.open_questions(_entries()),
            parse_shared(ENTRIES / "shared.yaml").questions,
            page.paths_out_of_reach(_entries()),
            {item.tool: len(item.unsent) for item in _assessments() if item.unsent},
        )
        == block
    )
    definitions = page.live_tool_definitions()
    assert definitions.keys() == snapshot_live_registrars().universe and len(definitions) == 55
    for name, definition in definitions.items():
        assert _row(block, name)
        section = block.split(f"**`{name}`**", 1)[1].split("\n**`", 1)[0]
        properties = definition["parameters"].get("properties", {})
        assert isinstance(properties, dict)
        assert re.findall(r"^\| `([^`]+)` \|", section, re.M) == list(properties)
    assert not _find(block, "no_such_tool")


def _find(block: str, name: str) -> list[str]:
    return [line for line in block.splitlines() if f"`{name}`" in line]


def test_the_page_takes_the_effect_of_a_session_tool_from_its_declaration(inventory: _Inventory) -> None:
    block = page.render_block(*inventory, {}, (), (), {})
    effects = {name: _row(block, name).split(" | ")[2] for name in SESSION_TOOL_NAMES}
    assert effects == {
        "new_session": "Changes saved sessions and the draft",
        "save_session": "Changes saved sessions",
        "load_session": "Changes the draft",
        "list_sessions": "Reads",
        "delete_session": "Changes saved sessions",
        "generate_yaml": "Reads",
    }
    assert "| Tool | First sentence of what a model is told | Effect |" in block


def test_a_tool_cannot_be_missing_from_the_page(inventory: _Inventory) -> None:
    records, verdicts = inventory
    with pytest.raises(ValueError, match=rf"tools and definitions differ.*{records[0].tool.value}"):
        page.render_block(records[1:], verdicts[1:], {}, (), (), {})
    with pytest.raises(ValueError, match="verdicts and tools differ"):
        page.render_block(records, verdicts[::-1], {}, (), (), {})


def test_the_page_names_an_open_question_and_why_a_rule_was_taken_back(inventory: _Inventory) -> None:
    records, verdicts = inventory
    name = "get_expression_grammar"
    index = next(i for i, record in enumerate(records) if record.tool.value == name)
    first, second = (ClaimRef(records[index].tool, claim_id) for claim_id in ("effects.open", "result.open"))
    verdict = replace(evaluate_inventory(records[index], None), outstanding=(first, second))
    changed = (*verdicts[:index], verdict, *verdicts[index + 1 :])
    questions = {first: FindingBasis("What does it change?", "A run changed a file."), second: FindingBasis("What does it return?")}
    block = page.render_block(records, changed, questions, (), (), {})
    assert "Not yet verified: 2 open questions, below" in _row(block, name)
    assert f"- `{name}`, `effects.open`: What does it change? An earlier rule was taken back: A run changed a file.\n" in block
    assert f"- `{name}`, `result.open`: What does it return?\n" in block
    assert "open question" not in page.render_block(records, verdicts, {}, (), (), {})
    with pytest.raises(ValueError, match="belongs to no tool that owes it"):
        page.render_block(records, verdicts, questions, (), (), {})


def _asked(name: str, selector: ClaimSelector, because: str | None = None) -> SharedQuestion:
    owner = ClaimOwner(PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions")), None)
    return SharedQuestion(name, RequirementKind.TEACHING, "rule", FindingBasis(f"Is {name} so?", because), (owner,), (), selector)


def test_the_page_lists_a_shared_question_once_and_counts_it_for_each_tool_of_its_path(inventory: _Inventory) -> None:
    records, verdicts = inventory
    web, planner = _asked("turn.a", ClaimSelector.WEB_TURN), _asked("planner.b", ClaimSelector.PLANNER_TURN, "A run showed more.")
    mcp, change = _asked("mcp.c", ClaimSelector.MCP_SESSION), _asked("change.d", ClaimSelector.GRAPH_MUTATIONS)
    every = _asked("path.e", ClaimSelector.EVERY_PATH)
    block = page.render_block(records, verdicts, {}, (web, planner, mcp, change, every), (), {})
    assert "\n5 questions about what a path does with every call are open." in block
    assert block.count("- `turn.a`: Is turn.a so?\n") == 1
    assert "- `planner.b`: Is planner.b so? An earlier rule was taken back: A run showed more.\n" in block
    # A verified tool stays verified. The grammar is read on the Web, by the planner and over MCP, and changes nothing.
    assert _row(block, "get_expression_grammar").endswith(
        "| Verified: one argument contract on 7 paths, with the shared difference below. 4 open questions about its paths |"
    )
    assert _row(block, "set_metadata").endswith("its rules are not reviewed. 4 open questions about its paths |")
    assert _row(block, "list_sessions").endswith("its rules are not reviewed. 2 open questions about its paths |")
    assert _row(block, "request_advisor_hint").endswith("its rules are not reviewed. 2 open questions about its paths |")
    one = page.render_block(records, verdicts, {}, (planner,), (), {})
    assert "\nOne question about what a path does with every call is open." in one
    assert _row(one, "get_expression_grammar").endswith(". 1 open question about its paths |")
    assert "question" not in _row(one, "set_metadata")
    assert "question" not in page.render_block(records, verdicts, {}, (), (), {})


def test_the_page_shows_each_path_on_which_a_tool_is_said_never_to_fail(inventory: _Inventory) -> None:
    records, verdicts = inventory
    grammar, blobs = ToolId("get_expression_grammar"), ToolId("list_blobs")
    beyond = (
        (grammar, OutOfReach("web", "It has a session.")),
        (grammar, OutOfReach("planner", "It has a | session.")),
        (blobs, OutOfReach("web", "It has a session.")),
    )
    block = page.render_block(records, verdicts, {}, (), beyond, {})
    listed = block.partition("one test of its argumentless handler covers every listed path.\n\n")[2].partition("\n\n")[0]
    assert listed.split("\n") == [
        "- `get_expression_grammar`, `web`: It has a session.",
        "- `get_expression_grammar`, `planner`: It has a \\| session.",
        "- `list_blobs`, `web`: It has a session.",
    ]
    # A verified contract does not hide it.
    assert _row(block, "get_expression_grammar").endswith(
        "with the shared difference below. One handler test supports the claim that the tool never fails across 2 paths |"
    )
    assert _row(block, "list_blobs").endswith("One handler test supports the claim that the tool never fails across 1 path |")
    assert "handler test" not in _row(block, "set_metadata")
    assert "read in the code" not in page.render_block(records, verdicts, {}, (), (), {})
    with pytest.raises(ValueError, match="belongs to no tool"):
        page.render_block(records, verdicts, {}, (), ((ToolId("no_such_tool"), beyond[0][1]),), {})


def test_the_page_says_what_the_proof_says(inventory: _Inventory) -> None:
    records, verdicts = inventory
    name = "get_expression_grammar"
    index = next(i for i, record in enumerate(records) if record.tool.value == name)

    def row(verdict: ComputedInventoryVerdict) -> str:
        return _row(page.render_block(records, (*verdicts[:index], verdict, *verdicts[index + 1 :]), {}, (), (), {}), name)

    base = evaluate_inventory(records[index], None)
    assert "Verified: one argument contract on 7 paths, with the shared difference below" in _row(
        page.render_block(records, verdicts, {}, (), (), {}), name
    )
    assert "1 of them has a verified contract" in page.render_block(records, verdicts, {}, (), (), {})
    none = tuple(evaluate_inventory(record, None) for record in records)
    assert "0 of them have a verified contract" in page.render_block(records, none, {}, (), (), {})
    assert "Not yet verified: its rules are not reviewed" in _row(page.render_block(records, none, {}, (), (), {}), "set_metadata")
    rules = tuple(ClaimRef(base.tool, f"rule.{number}") for number in range(3))
    assert "Not yet verified: 3 rules not fully shown" in row(replace(base, outstanding=rules))
    verified = replace(base, verdict=InventoryVerdict.VERIFIED, outstanding=())
    assert row(verified).endswith("| Verified: one argument contract on 7 paths |")
    assert "with the shared difference below" in row(replace(verified, shared_exception=True))
    divergent = row(replace(base, verdict=InventoryVerdict.DIVERGENT))
    assert "Known difference from its rule" in divergent and "erified" not in divergent


def test_the_block_replaces_only_what_is_between_its_markers() -> None:
    text = f"before\n{page.BEGIN}\nold\n{page.END}\nafter\n"
    block = f"{page.BEGIN}\nnew\n{page.END}"
    assert page.with_block(text, block) == f"before\n{block}\nafter\n"
    for broken in ("before\nafter\n", text + text, f"{page.END}\n{page.BEGIN}\n"):
        with pytest.raises(ValueError, match="between its two markers"):
            page.with_block(broken, block)


def test_the_page_counts_apart_what_an_accepted_proposal_is_not_asked(inventory: _Inventory) -> None:
    records, verdicts = inventory
    block = page.render_block(records, verdicts, {}, (), (), {ToolId("set_metadata"): 19, ToolId("remove_edge"): 1})
    assert _row(block, "set_metadata").endswith(". 19 checks apply when the model sends the call. Acceptance uses the stored arguments. |")
    assert _row(block, "remove_edge").endswith(". 1 check applies when the model sends the call. Acceptance uses the stored arguments. |")
    assert "Acceptance uses" not in _row(block, "set_source")
    with pytest.raises(ValueError, match="belongs to no tool"):
        page.render_block(records, verdicts, {}, (), (), {ToolId("no_such_tool"): 1})
